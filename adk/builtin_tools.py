"""Built-in tools — core capabilities that work WITHOUT AitherOS/awnode.

These give agents real autonomy in standalone mode:
  - File I/O (read, write, edit, list, search)
  - Shell execution (subprocess with timeout + capture)
  - Python REPL (isolated exec with output capture)
  - Web search/fetch (via DuckDuckGo + httpx)
  - Secrets store (local encrypted keyring, no AitherSecrets needed)

When awnode is available, these are SUPPLEMENTED (not replaced) by the
449 MCP tools. Built-in tools always work offline.

Usage:
    from adk.builtin_tools import register_builtin_tools

    agent = AitherAgent("demiurge")
    register_builtin_tools(agent, categories=["file_io", "shell", "web"])
"""

from __future__ import annotations

import ast
import asyncio
import contextlib
import io
import json
import logging
import os
import re
import subprocess
import sys
import threading
import time
from contextlib import redirect_stdout, redirect_stderr
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from adk.agent import AitherAgent

from adk.turn_cwd import current as _turn_cwd, in_turn_cwd

logger = logging.getLogger("adk.builtin_tools")

# Safety: directories agents can access (expandable via AITHER_ALLOWED_ROOTS).
# On a DESKTOP (Windows / macOS) the agent is the signed-in user's own assistant, so their
# home folder is in scope too: measured 2026-10-05, "what are the 3 biggest files in my
# Downloads folder?" answered "Path outside allowed roots" while shell_exec, in the same
# agent, could already read the whole disk. Linux (servers, containers) keeps the cwd only.
_DEFAULT_ALLOWED_ROOTS = [os.getcwd()] + (
    [os.path.expanduser("~")] if sys.platform in ("win32", "darwin") else []
)
_ALLOWED_ROOTS: list[str] | None = None

# A PROJECT agent (a folder scaffolded by `adk init`: agent.py + config.yaml) gets
# the project folder as its only default root -- NOT the home folder. Measured
# 2026-11-12 (adk 3.8.105): a scaffolded agent asked to read a canary file beside
# its project folder read it, because on a desktop every agent inherited the
# signed-in user's whole home. The home default above stays for the personal
# assistant, which is not run from a project folder.
#
# Project config (config.yaml):
#     files:
#       allowed_roots: ["../shared-data", "D:/datasets"]   # extra folders
#       full_machine: false   # true = no boundary at all; announced loudly
PROJECT_AGENT_FILE = "agent.py"
PROJECT_CONFIG_FILE = "config.yaml"
FULL_MACHINE_ENV = "AITHER_FILES_FULL_MACHINE"
_FULL_MACHINE: bool | None = None
_FULL_MACHINE_ANNOUNCED = False


def _project_dir() -> Path | None:
    """The scaffolded project this process serves, or None.

    The working directory when it holds ``agent.py`` (``adk run`` and
    ``python agent.py`` are both documented as run from the project folder),
    else the folder of the ``agent.py`` being run as the main script.
    """
    try:
        cwd = Path.cwd()
        if (cwd / PROJECT_AGENT_FILE).is_file():
            return cwd
        main = getattr(sys.modules.get("__main__"), "__file__", "") or ""
        if main and Path(main).name == PROJECT_AGENT_FILE and Path(main).is_file():
            return Path(main).resolve().parent
    except Exception:  # noqa: BLE001 -- no project is the safe answer's input, not its result
        return None
    return None


def _project_files_config(project: Path | None) -> dict:
    """The ``files:`` mapping of the project's config.yaml ({} when absent/unreadable)."""
    if project is None:
        return {}
    try:
        import yaml

        data = yaml.safe_load((project / PROJECT_CONFIG_FILE).read_text(encoding="utf-8")) or {}
        files = data.get("files") if isinstance(data, dict) else None
        return files if isinstance(files, dict) else {}
    except Exception as exc:  # noqa: BLE001 -- an unreadable config grants nothing
        if (project / PROJECT_CONFIG_FILE).exists():
            logger.warning("config.yaml `files:` not read (%s); no extra file roots", exc)
        return {}


def _default_roots() -> list[str]:
    """The project folder for a project agent; else the historical defaults."""
    project = _project_dir()
    if project is None:
        return list(_DEFAULT_ALLOWED_ROOTS)
    roots = [str(project)]
    for extra in _project_files_config(project).get("allowed_roots") or []:
        if not extra:
            continue
        p = Path(os.path.expanduser(str(extra)))
        roots.append(str(p if p.is_absolute() else project / p))
    return roots


def _full_machine() -> bool:
    """The explicit opt-out: no file boundary at all. Off unless asked for."""
    global _FULL_MACHINE, _FULL_MACHINE_ANNOUNCED
    if _FULL_MACHINE is None:
        env = os.getenv(FULL_MACHINE_ENV, "").strip().lower()
        if env:
            _FULL_MACHINE = env in ("1", "true", "yes", "on")
        else:
            _FULL_MACHINE = _project_files_config(_project_dir()).get("full_machine") is True
    if _FULL_MACHINE and not _FULL_MACHINE_ANNOUNCED:
        _FULL_MACHINE_ANNOUNCED = True
        msg = ("FILE BOUNDARY OFF: this agent's file tools can read and write ANY file "
               "this user account can (files.full_machine / "
               f"{FULL_MACHINE_ENV}). Remove the setting to confine it to its folder.")
        logger.warning(msg)
        print(f"\n!!! {msg}\n", file=sys.stderr, flush=True)
    return bool(_FULL_MACHINE)


def _get_allowed_roots() -> list[str]:
    global _ALLOWED_ROOTS
    if _ALLOWED_ROOTS is None:
        extra = os.getenv("AITHER_ALLOWED_ROOTS", "")
        _ALLOWED_ROOTS = _default_roots() + [r for r in extra.split(";") if r]
    return _ALLOWED_ROOTS


def set_allowed_roots(roots: list[str]) -> None:
    """Explicit override of the agent's writable roots. Resets the memoized
    cache so it takes effect immediately (env-only binding is a no-op after
    the first file-tool call, which memoizes _ALLOWED_ROOTS)."""
    global _ALLOWED_ROOTS
    _ALLOWED_ROOTS = _default_roots() + [r for r in roots if r]


def _outside_roots(path: str) -> str:
    """The refusal a caller can act on: name the roots it may use.

    Measured 2026-10-27: an agent retried the identical out-of-roots read five
    times because the error named the offending path and nothing else. The list
    is short and the caller could already enumerate it by asking.
    """
    try:
        roots = [str(r) for r in _get_allowed_roots()]
    except Exception:  # noqa: BLE001 -- the refusal still stands
        roots = []
    return json.dumps({
        "error": (f"Path outside allowed roots: {path} -- this agent's files are "
                  f"confined to {', '.join(roots) or '(no root)'}. To allow another "
                  "folder, add it to files.allowed_roots in config.yaml "
                  "(or AITHER_ALLOWED_ROOTS)."),
        "allowed_roots": roots,
        "hint": "re-issue with a path under one of allowed_roots"})


def _real(path: str | os.PathLike) -> str:
    """Fully resolved, case-folded spelling: symlinks and junctions followed,
    ``..`` collapsed, Windows 8.3 short names expanded, ``\\\\?\\`` stripped."""
    return os.path.normcase(os.path.realpath(os.fspath(path)))


def _under(real_path: str, root: str | os.PathLike) -> bool:
    """Component-wise containment (never a string prefix: ``C:/Users/al`` is not
    inside ``C:/Users/a``). Another drive or a UNC share is simply not inside."""
    try:
        real_root = _real(root)
        return os.path.commonpath([real_path, real_root]) == real_root
    except (ValueError, OSError):
        return False


def _is_safe_path(path: str) -> bool:
    """Check if a path is within allowed roots.

    When a pack scope is active (pack-UI bridge invocation), the ONLY allowed
    root is that pack's data dir — fail-closed so a pack UI can never read the
    owner's unrelated files through the built-in file tools. The full-machine
    opt-out never widens a pack scope.
    """
    try:
        from adk.pack_scope import get_pack_scope, path_in_scope
        if get_pack_scope() is not None:
            return path_in_scope(path)
    except ImportError:
        pass
    try:
        text = os.fspath(path)
        if not text or "\x00" in text:
            return False
        if _full_machine():
            return True
        # The Win32 device namespace (\\.\PhysicalDrive0, \\.\pipe\x) is not a file tree.
        if text.replace("/", "\\").startswith("\\\\.\\"):
            return False
        real = _real(text)
        return any(_under(real, r) for r in _get_allowed_roots())
    except Exception:
        return False


def _safe_entries(items, base: Path):
    """Only the entries of a glob that really live inside the allowed roots.

    A pattern may carry ``..`` and a tree may hold a link that points elsewhere;
    either would list or read files the boundary check on ``base`` never saw.
    """
    verdicts: dict = {}
    for item in items:
        parent = item.parent
        ok = verdicts.get(parent)
        if ok is None:
            ok = verdicts[parent] = _is_safe_path(str(parent))
        if not ok:
            continue
        if item.is_symlink() and not _is_safe_path(str(item)):
            continue                              # a link: judged by where it lands
        yield item


# ─────────────────────────────────────────────────────────────────────────────
# File I/O Tools
# ─────────────────────────────────────────────────────────────────────────────

@in_turn_cwd
def file_read(path: str, start_line: int = 0, end_line: int = 0, **_ignored) -> str:
    """Read a file from disk. Returns file contents.

    path: Absolute or relative file path
    start_line: Start reading from this line (0 = beginning)
    end_line: Stop reading at this line (0 = end of file)
    """
    if not _is_safe_path(path):
        return _outside_roots(path)
    try:
        p = Path(path)
        if not p.exists():
            _alt, _note = _resolve_missing_path(path)
            if not _alt:
                return json.dumps({"error": f"File not found: {path}",
                                   "hint": _note or ("Locate the file with a "
                                                     "search and use the path "
                                                     "the search reported.")})
            p = Path(_alt)
        if p.stat().st_size > 10_000_000:  # 10MB limit
            return json.dumps({"error": "File too large (>10MB)"})
        content = p.read_text(encoding="utf-8", errors="replace")
        if start_line or end_line:
            lines = content.split("\n")
            start = max(0, start_line - 1) if start_line else 0
            end = end_line if end_line else len(lines)
            content = "\n".join(lines[start:end])
        return content
    except Exception as e:
        return json.dumps({"error": str(e)})


def _eol_of(raw: str) -> str:
    """The line ending a file actually uses, so an edit keeps it.

    Measured 2026-08-22 on SWE-bench-Live falcon-2366, driven from a Windows host:
    `Path.write_text` translates every LF to CRLF, so ONE exact-match edit in a Linux
    checkout came back as a 616-line whole-file rewrite (616 insertions / 616
    deletions, zero semantic change under --ignore-cr-at-eol). The graded patch was
    line-ending noise and nothing in the tool result said so. The rule is: the file
    decides, never the host.
    """
    crlf = raw.count(CR_LF)
    lf = raw.count(LF) - crlf
    return CR_LF if crlf > lf else LF


CR_LF = "\r\n"
LF = "\n"


@in_turn_cwd
def file_write(path: str, content: str, mode: str = "overwrite", **_ignored) -> str:
    """Write content to a file on disk.

    path: File path to write to
    content: Content to write
    mode: 'overwrite' or 'append'
    """
    if not _is_safe_path(path):
        return _outside_roots(path)
    try:
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        # newline="" = write the bytes the caller gave, never the host's line
        # ending. On append, match whatever the file already uses (see _eol_of).
        if mode == "append":
            if p.exists():
                with open(p, "r", encoding="utf-8", newline="") as f:
                    eol = _eol_of(f.read())
                content = content.replace(CR_LF, LF).replace(LF, eol)
            with open(p, "a", encoding="utf-8", newline="") as f:
                f.write(content)
        else:
            p.write_text(content, encoding="utf-8", newline="")
        return json.dumps({"success": True, "path": str(p), "bytes": len(content)})
    except Exception as e:
        return json.dumps({"error": str(e)})


def _resolve_missing_path(path: str, max_hits: int = 5):
    """Locate a file the caller named wrongly, or explain what was found.

    MEASURED, and it overturned two earlier theories. On the A9 arm the
    dominant `file_edit` failure was NOT bad `old_text` at all -- it was
    `File not found`, 7 of 16 misses, including
    `dev/babel/babel/dates.py`: a real file under a prefix the model invented.
    (The theories it replaced: "the model edits without reading" -- false, only
    6 of 39 edits targeted an unread file; and "the content is evicted from
    context" -- false, failed edits sit at median distance 2 from the read,
    identical to successful ones.)

    So the model knows WHICH file it wants and cannot spell the path to it. A
    unique basename match under an allowed root is therefore not a guess, it is
    the file -- and resolving it is the difference between a turn spent and a
    turn wasted. Ambiguity is REPORTED rather than picked: two files named
    `utils.py` are a question only the caller can answer, and choosing one
    silently would edit the wrong file while reporting success.

    Returns (resolved_path | None, note).
    """
    try:
        want = Path(path).name
        if not want:
            return None, ""
        roots = []
        for r in (os.environ.get("AITHER_ALLOWED_ROOTS") or "").split(os.pathsep):
            r = r.strip()
            if r and Path(r).is_dir():
                roots.append(Path(r))
        if not roots:
            return None, ""
        hits = []
        for root in roots:
            for cand in root.rglob(want):
                if cand.is_file() and _is_safe_path(str(cand)):
                    hits.append(cand)
                    if len(hits) > max_hits:
                        break
            if len(hits) > max_hits:
                break
        if len(hits) == 1:
            return str(hits[0]), f"path resolved by basename to {hits[0]}"
        if len(hits) > 1:
            names = ", ".join(str(h) for h in hits[:max_hits])
            return None, f"{len(hits)} files match {want!r}: {names}"
        return None, ""
    except Exception as e:  # noqa: BLE001
        # Say WHY the search failed instead of folding it into the caller's
        # bare "File not found". A permission error on the tree walk and a
        # genuinely absent file produce the SAME message otherwise, and they
        # need opposite fixes -- the exact silence this resolver exists to end.
        return None, f"path search failed ({type(e).__name__}: {e})"


def _edit_miss_diagnosis(content: str, old_text: str, max_chars: int = 700) -> dict:
    """Explain WHY an exact-match edit missed, instead of just saying it did.

    `{"error": "old_text not found in file"}` is a dead end: it tells the model
    that its guess was wrong and nothing about how, so the only move left is to
    guess again. Measured 2026-08-21 on a 12-instance SWE-bench-Live run, an 8B
    agent failed **26 of 39** `file_edit` calls this way (67%), including one
    instance that retried the SAME failing edit four times on one file. A 27B on
    the identical harness failed 0 of 14 -- so this error message is most
    expensive exactly where the model is weakest, and it is the difference
    between a retry that can converge and one that cannot.

    Three causes are separated because they need different corrections:
      * whitespace/indentation only  -> re-copy the line verbatim;
      * present but not unique       -> add surrounding context;
      * genuinely absent             -> here is the closest region we found.
    """
    import difflib

    norm = lambda t: " ".join(t.split())          # noqa: E731
    if norm(old_text) and norm(old_text) in norm(content):
        return {"reason": "whitespace_or_indentation",
                "hint": ("The text IS present but its WHITESPACE or INDENTATION "
                         "differs. Re-read the file and copy the line exactly, "
                         "including leading spaces.")}

    stripped = old_text.strip()
    if stripped and stripped in content and stripped != old_text:
        return {"reason": "surrounding_whitespace",
                "hint": ("The text matches once stripped. Drop the leading or "
                         "trailing whitespace from old_text.")}

    lines = content.splitlines()
    first = (old_text.strip().splitlines() or [""])[0].strip()
    best_i, best_r = None, 0.0
    if first:
        for i, ln in enumerate(lines):
            r = difflib.SequenceMatcher(None, first, ln.strip()).ratio()
            if r > best_r:
                best_i, best_r = i, r
    if best_i is None or best_r < 0.5:
        return {"reason": "not_present",
                "hint": ("No similar text found. Read the file first and copy "
                         "the exact text you intend to replace.")}
    lo, hi = max(0, best_i - 3), min(len(lines), best_i + 6)
    nearest = "\n".join(lines[lo:hi])[:max_chars]
    return {"reason": "closest_match",
            "closest_line": best_i + 1,
            "similarity": round(best_r, 2),
            "nearest_text": nearest,
            "hint": ("Nearest region shown above. Copy from it EXACTLY -- "
                     "old_text must match the file byte for byte.")}


@in_turn_cwd
def file_edit(path: str, old_text: str, new_text: str, **_ignored) -> str:
    """Edit a file by replacing old_text with new_text (exact string match).

    path: File path to edit
    old_text: Exact text to find and replace
    new_text: Replacement text
    """
    if not _is_safe_path(path):
        return _outside_roots(path)
    try:
        p = Path(path)
        if not p.exists():
            _alt, _note = _resolve_missing_path(path)
            if not _alt:
                return json.dumps({"error": f"File not found: {path}",
                                   "hint": _note or ("Locate the file with a "
                                                     "search and use the path "
                                                     "the search reported.")})
            p = Path(_alt)
            path = _alt
        if old_text == new_text:
            # A replacement that changes nothing used to answer {"success": true}:
            # measured 2026-08-22 (falcon-2366), the agent "edited" twice with
            # old_text == new_text, was told both succeeded, stopped, and shipped
            # an empty change. Silence is not a pass; say it.
            return json.dumps({"error": "old_text and new_text are identical — "
                                        "nothing would change. Supply the NEW text."})
        with open(p, "r", encoding="utf-8", newline="") as f:
            raw = f.read()  # newline="" keeps CR; Path.read_text(newline=) is 3.13+
        eol = _eol_of(raw)
        content = raw.replace(CR_LF, LF)          # match on LF, whatever the file uses
        old_lf = old_text.replace(CR_LF, LF)
        if old_lf not in content:
            diag = _edit_miss_diagnosis(content, old_lf)
            return json.dumps({"error": "old_text not found in file", **diag})
        count = content.count(old_lf)
        if count > 1:
            return json.dumps({"error": f"old_text found {count} times — must be unique. Add more context."})
        new_content = content.replace(old_lf, new_text.replace(CR_LF, LF), 1)
        if eol != LF:
            new_content = new_content.replace(LF, eol)
        p.write_text(new_content, encoding="utf-8", newline="")
        return json.dumps({"success": True, "path": str(p)})
    except Exception as e:
        return json.dumps({"error": str(e)})


@in_turn_cwd
def file_list(path: str = ".", pattern: str = "*", **_ignored) -> str:
    """List files in a directory.

    path: Directory path to list
    pattern: Glob pattern to filter (default: *)
    """
    if not _is_safe_path(path):
        return _outside_roots(path)
    try:
        p = Path(path)
        if not p.is_dir():
            return json.dumps({"error": f"Not a directory: {path}"})
        entries = []
        for item in sorted(_safe_entries(p.glob(pattern), p))[:200]:
            entries.append({
                "name": item.name,
                "type": "dir" if item.is_dir() else "file",
                "size": item.stat().st_size if item.is_file() else 0,
            })
        return json.dumps({"path": str(p), "entries": entries, "count": len(entries)})
    except Exception as e:
        return json.dumps({"error": str(e)})


@in_turn_cwd
def file_search(path: str = ".", pattern: str = "", content_pattern: str = "",
                max_results: int = 50, file_glob: str = "",
                query: str = "", **_ignored) -> str:
    """Search for files by name pattern, optionally grep for content.

    path: Root directory to search
    pattern: Glob pattern for filenames (e.g. '**/*.py')
    content_pattern: Optional text to search for inside matching files
    max_results: Max files to return (default 50)

    `max_results` exists because the SIBLINGS have it. `code_search` and
    `repowise_search` both accept it, so a model reasonably generalises across
    the *_search family and calls `file_search(max_results=...)` -- which
    raised `unexpected keyword argument` and burned a whole turn on a HARD
    failure. Measured 2026-08-21 on a real agent run: three consecutive
    file_search calls failed that way inside one instance before the agent gave
    up. The result was recorded as the model failing to find the defect.

    An inconsistent tool family is a harness defect, not a model error: the
    model's inference was correct and only our signature disagreed. The limit
    was already hardcoded at 50 below, so this exposes an existing behaviour
    rather than adding one.

    WHY `**_ignored` AND THE ALIASES, rather than adding kwargs one at a time.
    Patching `max_results` alone was whack-a-mole: the very next run failed on
    `file_glob` (which `code_search` has), in a different instance. A tool that
    HARD-FAILS on an unexpected keyword converts a near-miss into a lost turn,
    and an agent with a 15-step budget cannot afford three of them. So unknown
    keywords are absorbed and REPORTED in the payload rather than raising --
    visible, so a real schema drift is still noticed, but never fatal.
    `file_glob` and `query` are accepted as aliases for `pattern` because that
    is unambiguously what a caller means by them.
    """
    pattern = pattern or file_glob or query or "**/*"
    if not _is_safe_path(path):
        return _outside_roots(path)
    try:
        p = Path(path)
        matches = []
        for item in _safe_entries(p.glob(pattern), p):
            if not item.is_file():
                continue
            if content_pattern:
                try:
                    text = item.read_text(encoding="utf-8", errors="replace")
                    if content_pattern not in text:
                        continue
                    # Find line numbers
                    lines = []
                    for i, line in enumerate(text.split("\n"), 1):
                        if content_pattern in line:
                            lines.append({"line": i, "text": line.strip()[:200]})
                            if len(lines) >= 5:
                                break
                    matches.append({"path": str(item), "matches": lines})
                except Exception:
                    continue
            else:
                matches.append({"path": str(item)})
            if len(matches) >= max(1, int(max_results or 50)):
                break
        payload = {"results": matches, "count": len(matches)}
        if _ignored:
            # Surface, never swallow: a silently-absorbed kwarg is how a real
            # schema drift hides. The call still succeeds.
            payload["ignored_kwargs"] = sorted(_ignored)
        return json.dumps(payload)
    except Exception as e:
        return json.dumps({"error": str(e)})


# ─────────────────────────────────────────────────────────────────────────────
# Shell & Python Execution
# ─────────────────────────────────────────────────────────────────────────────

def _windows_shell_argv(command: str) -> list[str] | None:
    """PowerShell argv for ``command`` on Windows, or None when no PowerShell exists.

    Measured 2026-10-05 on the owner's desk: the model (told it is on Windows /
    PowerShell) wrote ``Get-PSDrive -Name C``; shell_exec ran it through cmd.exe
    (shell=True), which answered "'Get-PSDrive' is not recognized", and the agent
    gave up on "how much free space is on my C drive". PowerShell also runs the
    cmd-style commands models reach for (dir, echo, type -- all aliases), so it is
    the right default; pwsh (7) first, Windows PowerShell 5.1 second.
    """
    import shutil

    exe = shutil.which("pwsh") or shutil.which("powershell")
    if not exe:
        return None
    return [exe, "-NoProfile", "-NonInteractive", "-Command", command]


def disk_usage(path: str = "") -> str:
    """Total, used and free space of the drive holding ``path`` (default: every local drive
    on Windows, ``/`` elsewhere), in bytes and GB.

    path: A drive or folder, e.g. "C:" or "/home". Empty = all drives (Windows) or "/".
    """
    import shutil
    import string

    def one(p: str) -> dict:
        u = shutil.disk_usage(p)
        gb = 1024 ** 3
        return {"path": p, "total_bytes": u.total, "used_bytes": u.used, "free_bytes": u.free,
                "total_gb": round(u.total / gb, 1), "used_gb": round(u.used / gb, 1),
                "free_gb": round(u.free / gb, 1)}

    target = (path or "").strip()
    try:
        if target:
            if sys.platform == "win32" and len(target) == 2 and target[1] == ":":
                target += "\\"
            return json.dumps({"drives": [one(target)]})
        if sys.platform == "win32":
            found = [f"{d}:\\" for d in string.ascii_uppercase if os.path.exists(f"{d}:\\")]
            return json.dumps({"drives": [one(d) for d in found]})
        return json.dumps({"drives": [one("/")]})
    except OSError as e:
        return json.dumps({"error": f"{type(e).__name__}: {e}", "path": target})


def shell_exec(command: str, timeout: int = 30) -> str:
    """Execute a shell command and return stdout + stderr. On Windows the command runs in
    PowerShell (pwsh, else Windows PowerShell; cmd.exe only when neither exists); elsewhere
    it is split and run directly, no shell. For free/used disk space call disk_usage instead.

    command: Shell command to run (PowerShell syntax on Windows)
    timeout: Maximum execution time in seconds (default 30)
    """
    import shlex

    # Block obviously dangerous patterns before execution
    _BLOCKED_PATTERNS = [
        "rm -rf /", "mkfs.", "dd if=", "> /dev/sd",
        ":(){ :|:", "chmod -R 777 /",
    ]
    cmd_lower = command.lower().strip()
    for pat in _BLOCKED_PATTERNS:
        if pat in cmd_lower:
            return json.dumps({"error": f"Blocked: dangerous pattern '{pat}'"})
    if "git" in cmd_lower and "commit" in cmd_lower:
        from adk.git_guards import ensure_for_command
        ensure_for_command(command, _turn_cwd())  # awgit commit guards; fail-soft inside

    try:
        # On Unix, avoid shell=True to prevent injection. On Windows, PowerShell
        # (see _windows_shell_argv); cmd.exe via shell=True only without one.
        ps_argv = _windows_shell_argv(command) if sys.platform == "win32" else None
        use_shell = sys.platform == "win32" and ps_argv is None
        cmd_arg = ps_argv or (command if use_shell else shlex.split(command))
        result = subprocess.run(
            cmd_arg,
            shell=use_shell,
            capture_output=True,
            text=True, encoding="utf-8", errors="replace",
            timeout=timeout,
            cwd=_turn_cwd(),
            stdin=subprocess.DEVNULL,
            # PowerShell 7 colours table headers with ANSI escapes the model then has to
            # read around; NO_COLOR makes it render plain text (measured 2026-10-05).
            env={**os.environ, "NO_COLOR": "1"} if ps_argv else None,
        )
        output = {
            "exit_code": result.returncode,
            "stdout": result.stdout[:50_000],
            "stderr": result.stderr[:10_000],
        }
        return json.dumps(output)
    except subprocess.TimeoutExpired:
        return json.dumps({"error": f"Command timed out after {timeout}s"})
    except Exception as e:
        return json.dumps({"error": str(e)})


_BLOCKED_DUNDER_ATTRS = frozenset({
    "__subclasses__", "__globals__", "__builtins__", "__import__",
    "__loader__", "__spec__", "__class__", "__bases__", "__mro__",
    "__code__", "__closure__", "__dict__", "__getattribute__",
    "__setattr__", "__delattr__", "__reduce__", "__reduce_ex__",
    "__init_subclass__", "__set_name__", "__wrapped__", "__func__",
    "__self__", "__module__", "__qualname__", "__file__", "__cached__",
    "__path__", "__package__", "__all__", "__traceback__",
    "tb_frame", "f_globals", "f_builtins", "f_locals", "f_back",
    "gi_frame", "cr_frame", "ag_frame",
})

_BLOCKED_NAMES = frozenset({
    "__builtins__", "__import__", "__loader__", "__spec__",
    "__subclasses__", "__globals__", "__file__", "__cached__",
    "eval", "exec", "compile", "open", "breakpoint",
    "globals", "locals", "vars", "input", "memoryview",
})

_FORMAT_ATTR_TRAVERSAL_RE = re.compile(
    r"\{[^}]*\.(?:__|tb_frame|f_globals|f_builtins|f_locals|f_back|gi_frame|cr_frame|ag_frame)"
)

# Allow safe pure-computation stdlib modules only (never sys, pathlib, os, subprocess)
_ALLOWED_MODULES = frozenset({
    "math", "json", "re", "datetime", "collections", "itertools",
    "functools", "string", "textwrap", "statistics", "random",
    "csv", "io", "base64", "hashlib", "urllib.parse",
})

_PYTHON_EXEC_DEFAULT_TIMEOUT = 10.0
_PYTHON_EXEC_MAX_TIMEOUT = 30.0


def _is_blocked_attr(name: str) -> bool:
    return not isinstance(name, str) or name.startswith("__") or name in _BLOCKED_DUNDER_ATTRS


def _safe_getattr(obj, name, *default):
    if _is_blocked_attr(name):
        raise AttributeError(f"Access to restricted attribute {name!r} is blocked in sandbox")
    return getattr(obj, name, *default)


def _safe_hasattr(obj, name) -> bool:
    if _is_blocked_attr(name):
        return False
    return hasattr(obj, name)


def _safe_dir(*args):
    names = dir(*args) if args else []
    return [n for n in names if not _is_blocked_attr(n)]


def _safe_type(obj):
    # Single-argument type(obj) only; disallow 3-argument dynamic class construction.
    return type(obj)


_SAFE_BUILTINS = {
    k: getattr(__builtins__, k) if hasattr(__builtins__, k) else __builtins__[k]
    for k in (
        "abs", "all", "any", "bool", "bytes", "callable", "chr", "dict",
        "divmod", "enumerate", "filter", "float", "format",
        "frozenset", "hash", "hex", "id", "int",
        "isinstance", "issubclass", "iter", "len", "list", "map", "max",
        "min", "next", "oct", "ord", "pow", "print", "range", "repr",
        "reversed", "round", "set", "slice", "sorted", "str", "sum",
        "tuple", "zip",
        # Exception types — code legitimately raises/catches these
        "Exception", "BaseException", "ValueError", "TypeError", "KeyError",
        "IndexError", "AttributeError", "RuntimeError", "NameError",
        "ZeroDivisionError", "ArithmeticError", "LookupError", "StopIteration",
        "AssertionError", "NotImplementedError", "OSError", "FileNotFoundError",
        "ImportError", "OverflowError", "PermissionError",
    )
    if (hasattr(__builtins__, k) if isinstance(__builtins__, type) else k in __builtins__)
}
_SAFE_BUILTINS.update({
    "getattr": _safe_getattr,
    "hasattr": _safe_hasattr,
    "dir": _safe_dir,
    "type": _safe_type,
})


def _restricted_import(name, globals=None, locals=None, fromlist=(), level=0):
    if level != 0:
        raise ImportError("Relative imports are not allowed in sandbox")
    if fromlist and any(not isinstance(item, str) or item.startswith("__") for item in fromlist):
        raise ImportError("Dunder imports are not allowed in sandbox")
    if name == "urllib":
        if fromlist and all(item == "parse" for item in fromlist):
            return __import__(name, globals, locals, fromlist, level)
        raise ImportError(
            f"Module '{name}' not allowed in sandbox. "
            f"Allowed: {', '.join(sorted(_ALLOWED_MODULES))}"
        )
    if name not in _ALLOWED_MODULES:
        raise ImportError(
            f"Module '{name}' not allowed in sandbox. "
            f"Allowed: {', '.join(sorted(_ALLOWED_MODULES))}"
        )
    return __import__(name, globals, locals, fromlist, level)


def _validate_python_exec_ast(code: str) -> None:
    """Validate Python source AST before execution to block sandbox escapes."""
    tree = ast.parse(code, filename="<sandbox>", mode="exec")
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute):
            if _is_blocked_attr(node.attr):
                raise PermissionError(
                    f"Access to restricted attribute {node.attr!r} is blocked in sandbox"
                )
        elif isinstance(node, ast.Name):
            if node.id in _BLOCKED_NAMES:
                raise PermissionError(
                    f"Access to restricted identifier {node.id!r} is blocked in sandbox"
                )
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name not in _ALLOWED_MODULES:
                    raise ImportError(
                        f"Module '{alias.name}' not allowed in sandbox. "
                        f"Allowed: {', '.join(sorted(_ALLOWED_MODULES))}"
                    )
        elif isinstance(node, ast.ImportFrom):
            if node.level != 0:
                raise ImportError("Relative imports are not allowed in sandbox")
            mod = node.module or ""
            if mod == "urllib":
                if not node.names or any(a.name != "parse" for a in node.names):
                    raise ImportError(
                        f"Module '{mod}' not allowed in sandbox. "
                        f"Allowed: {', '.join(sorted(_ALLOWED_MODULES))}"
                    )
            elif mod not in _ALLOWED_MODULES:
                raise ImportError(
                    f"Module '{mod}' not allowed in sandbox. "
                    f"Allowed: {', '.join(sorted(_ALLOWED_MODULES))}"
                )
            for alias in node.names:
                if alias.name.startswith("__"):
                    raise PermissionError(
                        f"Import of restricted attribute {alias.name!r} is blocked in sandbox"
                    )
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            if _FORMAT_ATTR_TRAVERSAL_RE.search(node.value):
                raise PermissionError(
                    "Format string attribute traversal is blocked in sandbox"
                )


_PYTHON_EXEC_RUNNER = r"""
import builtins as _b
import contextlib as _cl
import io as _io
import json as _json
import sys as _sys

_ALLOWED = frozenset({
    "math", "json", "re", "datetime", "collections", "itertools",
    "functools", "string", "textwrap", "statistics", "random",
    "csv", "io", "base64", "hashlib", "urllib.parse",
})
_BLOCKED_ATTRS = frozenset({
    "__subclasses__", "__globals__", "__builtins__", "__import__",
    "__loader__", "__spec__", "__class__", "__bases__", "__mro__",
    "__code__", "__closure__", "__dict__", "__getattribute__",
    "__setattr__", "__delattr__", "__reduce__", "__reduce_ex__",
    "__init_subclass__", "__set_name__", "__wrapped__", "__func__",
    "__self__", "__module__", "__qualname__", "__file__", "__cached__",
    "__path__", "__package__", "__all__", "__traceback__",
    "tb_frame", "f_globals", "f_builtins", "f_locals", "f_back",
    "gi_frame", "cr_frame", "ag_frame",
})

def _is_blocked(name):
    return not isinstance(name, str) or name.startswith("__") or name in _BLOCKED_ATTRS

def _safe_getattr(obj, name, *default):
    if _is_blocked(name):
        raise AttributeError(f"Access to restricted attribute {name!r} is blocked in sandbox")
    return _b.getattr(obj, name, *default)

def _safe_hasattr(obj, name):
    if _is_blocked(name):
        return False
    return _b.hasattr(obj, name)

def _safe_dir(*args):
    names = _b.dir(*args) if args else []
    return [n for n in names if not _is_blocked(n)]

def _safe_type(obj):
    return _b.type(obj)

def _restricted_import(name, globals=None, locals=None, fromlist=(), level=0):
    if level != 0:
        raise ImportError("Relative imports are not allowed in sandbox")
    if fromlist and any(not isinstance(i, str) or i.startswith("__") for i in fromlist):
        raise ImportError("Dunder imports are not allowed in sandbox")
    if name == "urllib":
        if fromlist and all(i == "parse" for i in fromlist):
            return _b.__import__(name, globals, locals, fromlist, level)
        raise ImportError(f"Module '{name}' not allowed in sandbox")
    if name not in _ALLOWED:
        raise ImportError(f"Module '{name}' not allowed in sandbox")
    return _b.__import__(name, globals, locals, fromlist, level)

_SAFE_NAMES = (
    "abs", "all", "any", "bool", "bytes", "callable", "chr", "dict",
    "divmod", "enumerate", "filter", "float", "format",
    "frozenset", "hash", "hex", "id", "int",
    "isinstance", "issubclass", "iter", "len", "list", "map", "max",
    "min", "next", "oct", "ord", "pow", "print", "range", "repr",
    "reversed", "round", "set", "slice", "sorted", "str", "sum",
    "tuple", "zip",
    "Exception", "BaseException", "ValueError", "TypeError", "KeyError",
    "IndexError", "AttributeError", "RuntimeError", "NameError",
    "ZeroDivisionError", "ArithmeticError", "LookupError", "StopIteration",
    "AssertionError", "NotImplementedError", "OSError", "FileNotFoundError",
    "ImportError", "OverflowError", "PermissionError",
)
_safe_builtins = {k: _b.getattr(_b, k) for k in _SAFE_NAMES if _b.hasattr(_b, k)}
_safe_builtins.update({
    "getattr": _safe_getattr,
    "hasattr": _safe_hasattr,
    "dir": _safe_dir,
    "type": _safe_type,
    "__import__": _restricted_import,
})

_code = _sys.stdin.read()
_out = _io.StringIO()
_err = _io.StringIO()
_ns = {"__builtins__": _safe_builtins}
_res = None
try:
    with _cl.redirect_stdout(_out), _cl.redirect_stderr(_err):
        _b.exec(_b.compile(_code, "<sandbox>", "exec"), _ns)
        if "result" in _ns:
            _res = _ns["result"]
except Exception as _exc:
    _err.write(f"\n{type(_exc).__name__}: {_exc}")

_payload = {
    "stdout": _out.getvalue()[:50_000],
    "stderr": _err.getvalue()[:10_000],
}
if _res is not None:
    try:
        _payload["result"] = _json.loads(_json.dumps(_res, default=str))
    except Exception:
        _payload["result"] = str(_res)
_sys.stdout.write(_json.dumps(_payload))
"""


def python_exec(code: str, timeout: float | None = None) -> str:
    """Execute Python code in an isolated, timeout-enforced restricted sandbox.

    code: Python code to execute
    timeout: Optional execution timeout in seconds (default 10s, max 30s)
    """
    try:
        _validate_python_exec_ast(code)
    except Exception as e:
        return json.dumps({
            "stdout": "",
            "stderr": f"{type(e).__name__}: {e}",
        })

    if timeout is None:
        raw_t = os.getenv("AITHER_PYTHON_EXEC_TIMEOUT", "")
        try:
            effective_timeout = float(raw_t) if raw_t else _PYTHON_EXEC_DEFAULT_TIMEOUT
        except ValueError:
            effective_timeout = _PYTHON_EXEC_DEFAULT_TIMEOUT
    else:
        effective_timeout = float(timeout)
    effective_timeout = max(0.1, min(effective_timeout, _PYTHON_EXEC_MAX_TIMEOUT))

    sandbox_env = {"PATH": "", "PYTHONIOENCODING": "utf-8"}
    if sys.platform == "win32":
        for k in ("SYSTEMROOT", "WINDIR"):
            if os.environ.get(k):
                sandbox_env[k] = os.environ[k]

    try:
        proc = subprocess.run(
            [sys.executable, "-I", "-c", _PYTHON_EXEC_RUNNER],
            input=code,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=effective_timeout,
            env=sandbox_env,
        )
    except subprocess.TimeoutExpired:
        msg = f"Execution timed out after {effective_timeout:g}s"
        return json.dumps({
            "stdout": "",
            "stderr": f"TimeoutError: {msg}",
            "error": msg,
        })
    except Exception as e:
        return json.dumps({
            "stdout": "",
            "stderr": f"{type(e).__name__}: {e}",
        })

    if proc.returncode == 0 and proc.stdout:
        try:
            # Validate JSON structure from child worker
            json.loads(proc.stdout)
            return proc.stdout
        except ValueError as exc:
            logger.debug("sandbox worker output was not JSON: %s", exc)
    return json.dumps({
        "stdout": (proc.stdout or "")[:50_000],
        "stderr": (proc.stderr or f"Sandbox worker exited with code {proc.returncode}")[:10_000],
    })


# ─────────────────────────────────────────────────────────────────────────────
# Web Tools
# ─────────────────────────────────────────────────────────────────────────────

async def web_search(query: str, limit: int = 5, max_results: int = 0, **_extra: object) -> str:
    """Search the web using DuckDuckGo. Returns search results.

    query: Search query string
    limit: Maximum number of results (default 5)
    max_results: alias for `limit` (the other convention in this codebase)
    """

    # A small local model (e.g. the offline orchestrator) frequently emits
    # `max_results=` or an invented kwarg instead of `limit=`. A bare
    # `web_search(query, limit=5)` then raises TypeError, which the agent loop
    # surfaces as "no answer from the agent" after a long stall — the exact
    # symptom of a broken tool. Tolerate the alias and swallow stray kwargs so an
    # unknown argument degrades to a real search, never a crash.
    if max_results and max_results > 0:
        limit = max_results
    try:
        limit = int(limit)
    except (TypeError, ValueError):
        limit = 5
    if limit < 1:
        limit = 5

    # USE awfind -- the search client that already exists.
    #
    # Everything below this is a REGEX SCRAPE OF DUCKDUCKGO'S HTML, and its
    # failure mode is the bad one: when the markup changes the title selector
    # keeps matching while the snippet pattern stops, so results come back with
    # titles, URLs and EMPTY TEXT. That reads as "the web had nothing useful"
    # rather than as a broken tool, and it is the class this repo's pack
    # contract checker exists for.
    #
    # The first fix here hand-rolled an httpx POST at the service. That was the
    # same mistake one layer over: `awfind` IS the client for exactly this
    # service -- typed rows, mode selection, a bearer that is the CALLER's, and
    # it RAISES rather than returning an empty list, because "the search failed"
    # and "the search matched nothing" are different facts. Reimplementing it
    # produced a second thing to keep in step with a service neither of us owns.
    #
    # Configured by ENV with no default host: this package ships to PyPI and
    # must carry nobody's topology, and a URL nobody set cannot go stale.
    # ENV FIRST, THEN THE USER'S OWN CONFIG -- and the second half is why this
    # lane had never once run. Measured 2026-08-23 on the author's box: awfind
    # was installed, AitherSearch was Up 2 hours (healthy) publishing 8114, and
    # neither env var was set anywhere in the tree -- one reader, zero writers.
    # So EVERY search fell through to the DuckDuckGo scrape below, which is the
    # failure this function's own comment warns about, and the user-visible
    # symptom was exactly what that comment predicts: results with titles and
    # no usable snippets, reported as "the web had nothing useful".
    #
    # An env-only switch is a switch nothing flips. ~/.aither/config.* is the
    # store the ADK already reads and the user already owns, so honouring it
    # keeps the PyPI package carrying nobody's topology while giving the box
    # that HAS a search service a way to say so.
    _cfg: dict = {}
    try:
        from adk.config import load_saved_config

        _cfg = load_saved_config() or {}
    except Exception:
        _cfg = {}

    def _resolve(*names: str) -> str:
        for n in names:
            v = os.environ.get(n)
            if v:
                return v
        for n in names:
            v = _cfg.get(n.lower().replace("adk_", "").replace("aither_", ""))
            if v:
                return str(v)
        return ""

    def _a30sh_auth_headers(pathname: str = "/api/search") -> dict[str, str]:
        _hkey = _resolve("AWBEAM_EDGE_SIGNING_KEY")
        if _hkey:
            import hashlib as _hl
            import hmac as _hm
            import time as _tm

            _ts = str(int(_tm.time()))
            _sig = _hm.new(
                _hkey.encode("utf-8"),
                f"awdk:{_ts}:{pathname}".encode("utf-8"),
                _hl.sha256,
            ).hexdigest()
            return {"X-A30-Service": "awdk", "X-A30-Ts": _ts, "X-A30-Sig": _sig}
        _tok = _resolve("ADK_A30_API_KEY", "A30_API_KEY", "AITHER_ACCESS_TOKEN")
        if not _tok:
            try:
                _auth_p = Path.home() / ".aither" / "auth.json"
                if _auth_p.is_file():
                    _auth_d = json.loads(_auth_p.read_text(encoding="utf-8"))
                    _tok = str(_auth_d.get("access_token") or "").strip()
                    if not _tok and isinstance(_auth_d.get("profiles"), dict):
                        _ap = str(_auth_d.get("active_profile") or "default")
                        _prof = _auth_d["profiles"].get(_ap) or next(
                            iter(_auth_d["profiles"].values()), {}
                        )
                        if isinstance(_prof, dict):
                            _tok = str(_prof.get("access_token") or "").strip()
            except Exception:
                _tok = ""
        return {"Authorization": f"Bearer {_tok}"} if _tok else {}

    async def _search_a30sh() -> str:
        _a30_url = (
            _resolve("ADK_A30_SH_URL", "AITHER_A30_SH_URL") or "https://a30.sh"
        ).strip()
        if _a30_url.lower() in ("off", "0", "false", "disabled", "none"):
            return ""
        _auth = _a30sh_auth_headers("/api/search")
        if not _auth:
            return ""
        try:
            import httpx

            async with httpx.AsyncClient(timeout=10.0) as _cl:
                _resp = await _cl.post(
                    f"{_a30_url.rstrip('/')}/api/search",
                    headers={
                        "Content-Type": "application/json",
                        "Accept": "application/json",
                        "User-Agent": "AitherADK/1.0",
                        **_auth,
                    },
                    json={
                        "query": query,
                        "mode": "quick",
                        "synthesize": False,
                        "max_results": limit,
                    },
                )
                if _resp.status_code != 200:
                    return ""
                _data = _resp.json()
            _rows = _data.get("results") or _data.get("sources") or []
            if not _rows:
                return ""
            _items = [
                {
                    "title": str(r.get("title") or "").strip(),
                    "url": str(r.get("url") or "").strip(),
                    "snippet": str(r.get("snippet") or "")[:340],
                    "specialist": str(r.get("specialist") or ""),
                }
                for r in _rows[:limit]
                if isinstance(r, dict) and (r.get("url") or r.get("title"))
            ]
            if not _items:
                return ""
            return json.dumps({
                "query": query,
                "provider": "a30.sh",
                "specialists_dispatched": _data.get("specialists_dispatched") or [],
                "results": _items,
            })
        except Exception:
            return ""

    _a30_primary = _resolve("ADK_A30_SH_PRIMARY").lower() in ("1", "true", "yes")
    if _a30_primary:
        _a30_hit = await _search_a30sh()
        if _a30_hit:
            return _a30_hit

    _svc = _resolve("ADK_SEARCH_URL", "AITHER_SEARCH_URL")
    if _svc:
        try:
            from awfind import FindClient

            # verify: never False. A private-CA deployment passes its bundle
            # path; anything else keeps full verification.
            _ca = _resolve("ADK_SEARCH_CA_BUNDLE")
            _client = FindClient(_svc, token=_resolve("ADK_SEARCH_TOKEN") or None,
                                 verify=_ca if _ca else True)
            _answer = _client.quick(query, limit=limit)
            _rows = list(_answer)
            if _rows:
                _nl = chr(10)
                return (_nl + _nl).join(
                    _nl.join([r.title or "", r.url or "", r.snippet or ""])
                    for r in _rows[:limit]
                )
            # Empty is not an error, but it is not an answer either: fall
            # through rather than report "nothing found" from a service that
            # may simply be warming up.
        except ImportError:
            pass  # awfind not installed -> try a30.sh, then DDG scrape
        except Exception:
            pass  # service down or refusing -> same

    if not _a30_primary:
        _a30_hit = await _search_a30sh()
        if _a30_hit:
            return _a30_hit

    try:
        import httpx
        async with httpx.AsyncClient(timeout=10.0, follow_redirects=True) as client:
            resp = await client.get(
                "https://html.duckduckgo.com/html/",
                params={"q": query},
                headers={"User-Agent": "AitherADK/1.0"},
            )
            resp.raise_for_status()
            text = resp.text

        # Parse results from HTML (simple extraction)
        results = []
        import re
        links = re.findall(r'class="result__a"[^>]*href="([^"]*)"[^>]*>(.*?)</a>', text)
        snippets = re.findall(r'class="result__snippet">(.*?)</a>', text, re.DOTALL)

        for i, (url, title) in enumerate(links[:limit]):
            snippet = snippets[i].strip() if i < len(snippets) else ""
            # Clean HTML tags
            title = re.sub(r'<[^>]+>', '', title).strip()
            snippet = re.sub(r'<[^>]+>', '', snippet).strip()
            # Decode DuckDuckGo redirect URL
            if "uddg=" in url:
                from urllib.parse import unquote, parse_qs, urlparse
                parsed = urlparse(url)
                params = parse_qs(parsed.query)
                url = unquote(params.get("uddg", [url])[0])
            results.append({"title": title, "url": url, "snippet": snippet[:300]})

        return json.dumps({"query": query, "results": results})
    except ImportError:
        return json.dumps({"error": "httpx required for web search"})
    except Exception as e:
        return json.dumps({"error": str(e)})


def _is_safe_url(url: str) -> bool:
    """Block SSRF: reject private IPs, localhost, metadata endpoints.

    The guard moved to ``adk.webfetch.is_safe_url`` so every fetch engine (httpx,
    Scrapling, the stealth browser) sits behind the same gate; this name stays
    for callers that imported it from here.
    """
    from adk.webfetch import is_safe_url
    return is_safe_url(url)


async def web_fetch(url: str, max_chars: int = 20000, stealth: bool = False) -> str:
    """Fetch a webpage and return its text content.

    url: URL to fetch
    max_chars: Maximum characters to return (default 20000)
    stealth: Use the anti-bot fetch ladder (needs the awdk[scrape] extra); default false
    """
    from adk.webfetch import fetch
    try:
        result = await fetch(url, max_chars=max_chars, stealth=stealth)
    except Exception as e:
        return json.dumps({"error": str(e)})
    if result.error and not result.text:
        return json.dumps({"error": result.error, "engine": result.engine, "status": result.status})
    return result.text[:max_chars]


# ─────────────────────────────────────────────────────────────────────────────
# Secrets Store (local, standalone)
# ─────────────────────────────────────────────────────────────────────────────

_secrets_cache: dict[str, str] | None = None
_SECRETS_FILE = Path(os.getenv("AITHER_DATA_DIR", os.path.expanduser("~/.aither"))) / "secrets.enc"
_SECRETS_FILE_LEGACY = _SECRETS_FILE.with_suffix(".json")


def _derive_key() -> bytes:
    """Derive an encryption key from machine-specific data."""
    import hashlib
    # Combine username + home dir + machine-specific salt. os.getlogin() needs a
    # controlling terminal and raises OSError under CI/daemons/containers — fall
    # back to getpass (env-based) there; the two agree on normal interactive
    # boxes, so existing secret files keep decrypting.
    try:
        user = os.getlogin()
    except OSError:
        import getpass
        user = getpass.getuser()
    material = f"{user}:{Path.home()}:aither-adk-secrets-v1"
    return hashlib.pbkdf2_hmac("sha256", material.encode(), b"adk-salt-v1", 100_000)


def _encrypt_secrets(data: dict) -> bytes:
    """XOR-based obfuscation with derived key. Not military-grade but prevents
    casual plaintext exposure in backups/cloud sync."""
    import hashlib
    key = _derive_key()
    plaintext = json.dumps(data).encode()
    stream = hashlib.sha256(key).digest()  # Expand key
    result = bytearray()
    for i, b in enumerate(plaintext):
        result.append(b ^ stream[i % len(stream)])
    return bytes(result)


def _decrypt_secrets(data: bytes) -> dict:
    """Reverse XOR obfuscation."""
    import hashlib
    key = _derive_key()
    stream = hashlib.sha256(key).digest()
    result = bytearray()
    for i, b in enumerate(data):
        result.append(b ^ stream[i % len(stream)])
    return json.loads(bytes(result).decode())


def _load_secrets() -> dict[str, str]:
    global _secrets_cache
    if _secrets_cache is not None:
        return _secrets_cache
    # Try encrypted file first
    if _SECRETS_FILE.exists():
        try:
            _secrets_cache = _decrypt_secrets(_SECRETS_FILE.read_bytes())
            return _secrets_cache
        except Exception:
            _secrets_cache = {}
    # Migrate legacy plaintext if exists
    if _SECRETS_FILE_LEGACY.exists():
        try:
            _secrets_cache = json.loads(
                _SECRETS_FILE_LEGACY.read_text(encoding="utf-8")
            )
            _save_secrets(_secrets_cache)  # Re-save encrypted
            _SECRETS_FILE_LEGACY.unlink()  # Remove plaintext
            return _secrets_cache
        except Exception:
            _secrets_cache = {}
    else:
        _secrets_cache = {}
    return _secrets_cache


def _save_secrets(data: dict[str, str]):
    global _secrets_cache
    _secrets_cache = data
    _SECRETS_FILE.parent.mkdir(parents=True, exist_ok=True)
    _SECRETS_FILE.write_bytes(_encrypt_secrets(data))
    # Restrict permissions
    try:
        os.chmod(_SECRETS_FILE, 0o600)
    except (OSError, AttributeError):
        pass  # Windows — best-effort


def secret_get(key: str) -> str:
    """Get a secret value by key. Checks env vars first, then local store.

    key: Secret key name
    """
    # Env var takes priority
    env_val = os.getenv(key)
    if env_val:
        return env_val
    secrets = _load_secrets()
    val = secrets.get(key)
    if val is None:
        return json.dumps({"error": f"Secret '{key}' not found"})
    return val


def secret_set(key: str, value: str) -> str:
    """Store a secret value. Persists to ~/.aither/secrets.json.

    key: Secret key name
    value: Secret value to store
    """
    secrets = _load_secrets()
    secrets[key] = value
    _save_secrets(secrets)
    return json.dumps({"success": True, "key": key})


def secret_list() -> str:
    """List all stored secret keys (values are NOT shown)."""
    secrets = _load_secrets()
    return json.dumps({"keys": list(secrets.keys()), "count": len(secrets)})


# ─────────────────────────────────────────────────────────────────────────────
# Creative Tools (AitherCanvas / ComfyUI)
# ─────────────────────────────────────────────────────────────────────────────

_CANVAS_URL = os.getenv("AITHER_CANVAS_URL", "http://localhost:8108")


def image_generate(
    prompt: str,
    negative_prompt: str = "",
    width: int = 1024,
    height: int = 1024,
    steps: int = 20,
) -> str:
    """Generate an image using AitherCanvas (ComfyUI).

    prompt: Detailed description of the image to generate
    negative_prompt: What to avoid in the image
    width: Image width in pixels (default 1024)
    height: Image height in pixels (default 1024)
    steps: Sampling steps (default 20)
    """
    try:
        import httpx
        resp = httpx.post(
            f"{_CANVAS_URL}/generate",
            json={
                "prompt": prompt,
                "negative_prompt": negative_prompt,
                "width": width,
                "height": height,
                "steps": steps,
            },
            timeout=300.0,
        )
        resp.raise_for_status()
        data = resp.json()
        result = data.get("result", data)
        images = result.get("images", [])
        if images:
            import base64 as b64mod
            out_dir = os.path.join(os.getcwd(), "generated")
            os.makedirs(out_dir, exist_ok=True)
            timestamp = int(time.time())
            path = os.path.join(out_dir, f"gen_{timestamp}.png")
            with open(path, "wb") as f:
                f.write(b64mod.b64decode(images[0]))
            return json.dumps({
                "success": True,
                "path": path,
                "base64": images[0][:100] + "...",
                "count": len(images),
            })
        if result.get("paths"):
            return json.dumps({"success": True, "paths": result["paths"]})
        return json.dumps({"success": False, "error": "No images in response"})
    except Exception as e:
        err_msg = str(e)
        if "ConnectError" in type(e).__name__ or "Connection refused" in err_msg:
            return json.dumps({
                "success": False,
                "error": "AitherCanvas not running locally. Use MCP bridge to access "
                         "cloud image generation: MCPBridge(api_key=...).call_tool('generate_image', ...)",
            })
        return json.dumps({"success": False, "error": err_msg})


def image_refine(
    image_path: str,
    prompt: str,
    denoise: float = 0.5,
    negative_prompt: str = "",
) -> str:
    """Refine an existing image using AitherCanvas (Img2Img).

    image_path: Path to the source image
    prompt: Prompt to guide the refinement
    denoise: Denoising strength 0.0-1.0 (lower preserves more)
    negative_prompt: What to avoid
    """
    try:
        import httpx
        resp = httpx.post(
            f"{_CANVAS_URL}/generate",
            json={
                "prompt": prompt,
                "negative_prompt": negative_prompt,
                "source_image_path": image_path,
                "denoise": denoise,
                "mode": "img2img",
            },
            timeout=300.0,
        )
        resp.raise_for_status()
        data = resp.json()
        result = data.get("result", data)
        images = result.get("images", [])
        if images:
            import base64 as b64mod
            out_dir = os.path.join(os.getcwd(), "generated")
            os.makedirs(out_dir, exist_ok=True)
            timestamp = int(time.time())
            path = os.path.join(out_dir, f"refine_{timestamp}.png")
            with open(path, "wb") as f:
                f.write(b64mod.b64decode(images[0]))
            return json.dumps({"success": True, "path": path, "count": len(images)})
        if result.get("paths"):
            return json.dumps({"success": True, "paths": result["paths"]})
        return json.dumps({"success": False, "error": "No images in response"})
    except Exception as e:
        err_msg = str(e)
        if "ConnectError" in type(e).__name__ or "Connection refused" in err_msg:
            return json.dumps({
                "success": False,
                "error": "AitherCanvas not running locally. Use MCP bridge for cloud access.",
            })
        return json.dumps({"success": False, "error": err_msg})


def image_smart(
    prompt: str,
    negative_prompt: str = "",
    width: int = 1024,
    height: int = 1024,
) -> str:
    """Smart generate — auto-detects diagram vs artistic image.

    prompt: Description of what to generate
    negative_prompt: What to avoid
    width: Image width (default 1024)
    height: Image height (default 1024)
    """
    try:
        import httpx
        resp = httpx.post(
            f"{_CANVAS_URL}/smart-generate",
            json={
                "prompt": prompt,
                "negative_prompt": negative_prompt,
                "width": width,
                "height": height,
            },
            timeout=300.0,
        )
        resp.raise_for_status()
        data = resp.json()
        result = data.get("result", data)
        images = result.get("images", [])
        if images:
            import base64 as b64mod
            is_diagram = bool(result.get("mermaid_code"))
            out_dir = os.path.join(os.getcwd(), "generated")
            os.makedirs(out_dir, exist_ok=True)
            prefix = "diagram" if is_diagram else "smart"
            timestamp = int(time.time())
            path = os.path.join(out_dir, f"{prefix}_{timestamp}.png")
            with open(path, "wb") as f:
                f.write(b64mod.b64decode(images[0]))
            out = {"success": True, "path": path, "is_diagram": is_diagram}
            if is_diagram:
                out["mermaid_code"] = result.get("mermaid_code", "")
            return json.dumps(out)
        return json.dumps({"success": False, "error": "No images in response"})
    except Exception as e:
        err_msg = str(e)
        if "ConnectError" in type(e).__name__ or "Connection refused" in err_msg:
            return json.dumps({
                "success": False,
                "error": "AitherCanvas not running locally. Use MCP bridge for cloud access.",
            })
        return json.dumps({"success": False, "error": err_msg})


# ─────────────────────────────────────────────────────────────────────────────
# Git tools — essential for coding agents
# ─────────────────────────────────────────────────────────────────────────────


@in_turn_cwd
def git_status(path: str = ".") -> str:
    """Show working tree status (modified, staged, untracked files)."""
    try:
        r = subprocess.run(
            ["git", "status", "--short"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10, cwd=path,
        )
        return r.stdout or "(clean)"
    except Exception as e:
        return f"Error: {e}"


@in_turn_cwd
def git_diff(path: str = ".", staged: bool = False) -> str:
    """Show file changes. Set staged=true for staged changes only."""
    cmd = ["git", "diff"]
    if staged:
        cmd.append("--staged")
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15, cwd=path)
        return r.stdout[:20000] or "(no changes)"
    except Exception as e:
        return f"Error: {e}"


@in_turn_cwd
def git_log(path: str = ".", count: int = 10) -> str:
    """Show recent commit history."""
    try:
        r = subprocess.run(
            ["git", "log", f"-{count}", "--oneline", "--no-decorate"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10, cwd=path,
        )
        return r.stdout or "(no commits)"
    except Exception as e:
        return f"Error: {e}"


@in_turn_cwd
def git_add(files: str, path: str = ".") -> str:
    """Stage files for commit. Use '.' for all changes."""
    try:
        r = subprocess.run(
            ["git", "add"] + files.split(),
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10, cwd=path,
        )
        return r.stdout + r.stderr or "Staged"
    except Exception as e:
        return f"Error: {e}"


@in_turn_cwd
def git_commit(message: str, path: str = ".") -> str:
    """Create a commit with the given message."""
    from adk.git_guards import ensure_repo
    ensure_repo(path)  # awgit commit guards (stale-revert, mass-delete); fail-soft inside
    try:
        r = subprocess.run(
            ["git", "commit", "-m", message],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15, cwd=path,
        )
        return r.stdout + r.stderr
    except Exception as e:
        return f"Error: {e}"


@in_turn_cwd
def git_branch_list(path: str = ".") -> str:
    """List all branches, marking the current one."""
    try:
        r = subprocess.run(
            ["git", "branch", "-a", "--no-color"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10, cwd=path,
        )
        return r.stdout or "(no branches)"
    except Exception as e:
        return f"Error: {e}"


# ─────────────────────────────────────────────────────────────────────────────
# Code search — grep/ripgrep for coding agents
# ─────────────────────────────────────────────────────────────────────────────


@in_turn_cwd
def code_search(pattern: str, path: str = ".", file_glob: str = "", max_results: int = 50) -> str:
    """Search code for a regex pattern. Uses ripgrep if available, falls back to grep.

    Args:
        pattern: Regex pattern to search for.
        path: Directory to search in.
        file_glob: Optional file pattern filter (e.g. '*.py', '*.ts').
        max_results: Max matching lines to return.
    """
    # Try ripgrep first (much faster)
    for cmd_name in ["rg", "grep"]:
        try:
            cmd = [cmd_name, "-n", "--no-heading"]
            if cmd_name == "rg":
                cmd.extend(["--max-count", str(max_results)])
                if file_glob:
                    cmd.extend(["--glob", file_glob])
            elif cmd_name == "grep":
                cmd.extend(["-r", f"--include={file_glob}" if file_glob else "-r"])
            cmd.extend([pattern, path])

            r = subprocess.run(
                cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30,
            )
            output = r.stdout[:30000]
            lines = output.strip().split("\n")
            if len(lines) > max_results:
                lines = lines[:max_results]
                lines.append(f"... ({len(output.strip().split(chr(10)))} total matches, showing {max_results})")
            return "\n".join(lines) or "(no matches)"
        except FileNotFoundError:
            continue
        except Exception as e:
            return f"Error: {e}"
    return "Error: neither rg nor grep found"


def repowise_search(query: str, max_results: int = 10) -> str:
    """Search codebase using Repowise semantic + keyword hybrid search.

    Uses the Repowise intelligence service for deep code understanding.
    Falls back to ripgrep code_search if Repowise is unavailable.

    Args:
        query: Natural language or keyword query
        max_results: Maximum results to return
    """
    import json as _json
    repowise_url = os.environ.get("AITHER_REPOWISE_URL", "http://localhost:7337")
    try:
        import httpx
        with httpx.Client(timeout=15) as client:
            resp = client.post(
                f"{repowise_url}/v1/search",
                json={"query": query, "limit": max_results},
            )
            if resp.status_code == 200:
                data = resp.json()
                results = []
                for r in data.get("results", []):
                    results.append({
                        "file": r.get("file", ""),
                        "symbol": r.get("symbol", ""),
                        "snippet": r.get("snippet", "")[:200],
                        "score": round(r.get("score", 0), 3),
                    })
                return _json.dumps({"results": results, "count": len(results), "source": "repowise"})
    except Exception:
        pass
    # Fallback to ripgrep
    return code_search(pattern=query, max_results=max_results)


async def _swarm_code_local(problem: str, mode: str = "forge", effort: int = 8) -> str:
    """Local A2A-based multi-agent dispatch for sovereign swarm coding.

    Runs a bounded fan-out of subtasks to local agents instead of calling Genesis.
    This is used when AITHER_OFFLINE=1 (sovereign mode).

    Args:
        problem: Task description
        mode: "llm" (text-only), "forge" (with tools/sandbox), "plan_only" (design only)
        effort: Effort level 1-10

    Returns:
        JSON string with status, plan, code, tests, artifacts keys
    """
    import json as _json

    try:
        from adk.a2a_dispatch import bounded_recursive_dispatch

        # Awaited, not scheduled: the sync version ran inside the agent's event loop,
        # so it could only create_task() and return {"status": "working"} -- the
        # result landed nowhere and the model was told work was underway that no one
        # would ever report.
        result = await bounded_recursive_dispatch(
            problem,
            max_depth=2,  # Bounded depth
            max_breadth=3,  # Bounded fan-out
        )
        return _json.dumps({
            "status": result.get("status", "unknown"),
            "plan": result.get("plan", "")[:2000],
            "code": "",  # Local dispatch doesn't generate code; that's follow-up work
            "tests": "",
            "artifacts": result.get("results", []),
        })
    except Exception as e:
        return _json.dumps({
            "status": "failed",
            "error": f"Local dispatch failed: {str(e)}",
        })


def _swarm_code_genesis(problem: str, mode: str, effort: int) -> str:
    """The blocking Genesis call; run off the event loop by ``swarm_code``."""
    import json as _json

    genesis_url = os.environ.get("AITHER_GENESIS_URL", "http://localhost:8001")
    try:
        import httpx
        resp = httpx.post(
            f"{genesis_url}/swarm/code/sync",
            json={"problem": problem, "mode": mode, "effort": effort},
            timeout=600,
        )
        if resp.status_code == 200:
            data = resp.json()
            return _json.dumps({
                "status": data.get("status", "unknown"),
                "plan": data.get("architect_plan", "")[:2000],
                "code": data.get("code", "")[:5000],
                "tests": data.get("tests", "")[:2000],
                "artifacts": data.get("artifacts", []),
            })
        return _json.dumps({"error": f"Genesis returned {resp.status_code}"})
    except Exception as e:
        return _json.dumps({"error": str(e)})


async def swarm_code(problem: str, mode: str = "forge", effort: int = 8) -> str:
    """Dispatch to AitherOS swarm coding engine for complex implementation tasks.

    The swarm runs 11 specialized agents in 4 phases:
    ARCHITECT -> SWARM (8 parallel) -> REVIEW -> JUDGE

    In sovereign (AITHER_OFFLINE=1) mode, uses local A2A dispatch instead of Genesis.
    In cloud mode, delegates to Genesis.

    Args:
        problem: Task or feature description to implement
        mode: "llm" (text-only), "forge" (with tools/sandbox), "plan_only" (design only)
        effort: Effort level 1-10 (affects model selection)
    """
    import json as _json

    # GATED: swarm coding drives the Genesis multi-agent engine — a paid-tier
    # capability. Free agents get a clear upgrade prompt instead of a dispatch.
    try:
        from adk.licensing import get_license_manager
        if not get_license_manager().can_use_swarm():
            return _json.dumps({
                "status": "failed",
                "error": (
                    "Swarm coding requires a Professional tier. Upgrade at "
                    "api.aitherium.com/portal/marketplace/packs"
                ),
            })
    except ImportError:
        pass

    # Sovereign (offline) mode: use local A2A dispatch
    if os.environ.get("AITHER_OFFLINE") == "1":
        return await _swarm_code_local(problem, mode, effort)

    # Cloud mode: the call blocks up to 600 s, so it runs in a worker thread; inline
    # it froze the daemon's event loop (every other session's stream) for that long.
    return await asyncio.to_thread(_swarm_code_genesis, problem, mode, effort)


def _fusion_build_sync(
    task: str,
    workspace_dir: str = "",
    tenant_id: str = "tnt_default",
    workspace_id: str = "ws_default",
    preset: str = "",
    *,
    mode: str = "code_edit",
    expedition_id: str = "",
    budget_seconds: float = 900.0,
    enable_neurons: bool = True,
    enable_mcts_checkpoints: bool = True,
    surface: str = "awdk",
    fusion_url: str = "",
) -> str:
    """Synchronous HTTP client for POST https://127.0.0.1:8150/v1/fusion/run."""
    import ssl as _ssl
    import urllib.error as _uerr
    import urllib.parse as _uparse
    import urllib.request as _ureq

    task_clean = (task or "").strip()
    if not task_clean:
        return json.dumps({"ok": False, "error": "task is required"})

    from adk._router_probe import probe_router_8150, router_base_url_from_env, urlopen_with_scheme_fallback

    explicit = (fusion_url or os.environ.get("AITHER_FUSION_URL", "")).strip()
    if explicit:
        run_url = explicit.rstrip("/")
        base_url = run_url[: -len("/v1/fusion/run")] if run_url.endswith("/v1/fusion/run") else run_url
    else:
        base_url = probe_router_8150(router_base_url_from_env(), timeout=1.5)
        run_url = base_url if base_url.endswith("/v1/fusion/run") else f"{base_url}/v1/fusion/run"
        if base_url.endswith("/v1/fusion/run"):
            base_url = base_url[: -len("/v1/fusion/run")]

    ws_dir = (workspace_dir or "").strip() or str(_turn_cwd() or os.getcwd())
    tid = (tenant_id or "").strip() or os.environ.get("AITHER_TENANT_ID", "tnt_default")
    wid = (workspace_id or "").strip() or os.environ.get("AITHER_WORKSPACE_ID", "ws_default")
    eff_preset = (preset or "").strip().lower()

    host = (_uparse.urlparse(run_url).hostname or "").lower()
    is_loopback = host in ("127.0.0.1", "localhost", "::1")
    ctx = None
    if run_url.startswith("https://") and is_loopback:
        ctx = _ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = _ssl.CERT_NONE

    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "X-Aither-Tenant": tid,
        "X-Aither-Workspace": wid,
    }

    # If the caller explicitly requested a preset, update the tenant/workspace policy first.
    if eff_preset in ("sovereign", "balanced", "max") and base_url:
        policy_body = json.dumps(
            {
                "tenant_id": tid,
                "workspace_id": wid,
                "preset": eff_preset,
                "apply_preset_defaults": True,
            }
        ).encode("utf-8")
        try:
            urlopen_with_scheme_fallback(
                f"{base_url}/v1/fusion/policy",
                data=policy_body,
                headers=headers,
                method="PUT",
                timeout=10.0,
                context=ctx,
            )
        except Exception as exc:
            logger.debug("fusion_build policy preset update skipped: %s", exc)

    payload: dict[str, Any] = {
        "task": task_clean,
        "workspace_dir": ws_dir,
        "tenant_id": tid,
        "workspace_id": wid,
        "surface": surface,
        "mode": mode,
        "budget_seconds": float(budget_seconds),
        "enable_neurons": bool(enable_neurons),
        "enable_mcts_checkpoints": bool(enable_mcts_checkpoints),
        "expedition_id": (expedition_id or "").strip(),
    }
    if eff_preset:
        payload["preset"] = eff_preset

    timeout = max(float(budget_seconds) + 30.0, 120.0)
    try:
        _used, status, raw_bytes = urlopen_with_scheme_fallback(
            run_url,
            data=json.dumps(payload).encode("utf-8"),
            headers=headers,
            method="POST",
            timeout=timeout,
            context=ctx,
        )
        text = raw_bytes.decode("utf-8", errors="replace")
        if status >= 400:
            return json.dumps({"ok": False, "status_code": status, "error": text[:500] or f"HTTP {status}"})
        return text
    except Exception as exc:
        return json.dumps({"ok": False, "error": str(exc)})


async def fusion_build(
    task: str,
    workspace_dir: str = "",
    tenant_id: str = "tnt_default",
    workspace_id: str = "ws_default",
    preset: str = "",
    mode: str = "code_edit",
    expedition_id: str = "",
    budget_seconds: float = 900.0,
    enable_neurons: bool = True,
    enable_mcts_checkpoints: bool = True,
) -> str:
    """Build or fix an app/codebase via live AitherOS Fusion (POST /v1/fusion/run).

    Routes the build through the multi-tier Fusion Center (local AitherZeal-35B +
    Qwen4 Architect + Ignis verifier + optional surgical closer) with Platform
    Neurons and MCTS checkpoints enabled.

    Args:
        task: App build or coding task description.
        workspace_dir: Target workspace directory on disk (defaults to current turn cwd).
        tenant_id: Tenant identifier sent via X-Aither-Tenant (default: tnt_default).
        workspace_id: Workspace identifier sent via X-Aither-Workspace (default: ws_default).
        preset: Optional Fusion preset override ("sovereign", "balanced", or "max").
        mode: Fusion execution mode (default: "code_edit").
        expedition_id: Optional Expedition ID to link telemetry/checkpoints.
        budget_seconds: Time budget in seconds (default: 900.0).
        enable_neurons: Fire platform neurons pre-flight for recall & telemetry (default: True).
        enable_mcts_checkpoints: Preserve MCTS checkpoints during build (default: True).
    """
    return await asyncio.to_thread(
        _fusion_build_sync,
        task,
        workspace_dir,
        tenant_id,
        workspace_id,
        preset,
        mode=mode,
        expedition_id=expedition_id,
        budget_seconds=budget_seconds,
        enable_neurons=enable_neurons,
        enable_mcts_checkpoints=enable_mcts_checkpoints,
    )


async def fusion_escalate(
    task: str,
    target: str = "antigravity",
    reason: str = "",
    local_summary: str = "",
    workspace_dir: str = "",
    estimated_cost_usd: float = 0.0,
    wait: bool = False,
    timeout_s: float = 120.0,
    tenant_id: str = "tnt_default",
    workspace_id: str = "ws_default",
) -> str:
    """Ping the owner with a Fairy Decision Card before escalating to Antigravity or a non-local model.

    Always try local $0 agents and models first. Call this tool when a task
    genuinely requires Google Antigravity or a paid cloud model (e.g.,
    ``antigravity``, ``google/gemini-4-neon``, ``deepseek-flash``, ``claude``).
    The owner sees a Fairy whisper with Stay Local ($0), Approve, and Escalate
    to Antigravity buttons; if ignored or timed out, execution stays local ($0).

    Args:
        task: Task description to escalate if approved.
        target: Target harness or non-local model (default: "antigravity").
        reason: Concise explanation of why local execution needs escalation.
        local_summary: What local agents already checked, built, or found.
        workspace_dir: Target workspace directory on disk.
        estimated_cost_usd: Estimated USD cost for cloud models (0.0 for Antigravity).
        wait: If True, wait up to ``timeout_s`` for the owner's Fairy answer.
        timeout_s: Max seconds to wait when ``wait=True`` (default: 120.0).
        tenant_id: Tenant id (default: tnt_default).
        workspace_id: Workspace id (default: ws_default).
    """
    import ssl as _ssl
    import urllib.parse as _uparse
    import urllib.request as _ureq

    task_clean = (task or "").strip()
    if not task_clean:
        return json.dumps({"ok": False, "error": "task is required"})
    from adk._router_probe import router_base_url_from_env, urlopen_with_scheme_fallback

    ws_dir = (workspace_dir or "").strip() or str(_turn_cwd() or os.getcwd())
    tid = (tenant_id or "").strip() or os.environ.get("AITHER_TENANT_ID", "tnt_default")
    wid = (workspace_id or "").strip() or os.environ.get("AITHER_WORKSPACE_ID", "ws_default")
    base_url = router_base_url_from_env()
    url = f"{base_url}/v1/fusion/escalate"

    def _call() -> str:
        host = (_uparse.urlparse(url).hostname or "").lower()
        ctx = None
        if url.startswith("https://") and host in ("127.0.0.1", "localhost", "::1"):
            ctx = _ssl.create_default_context()
            ctx.check_hostname = False
            ctx.verify_mode = _ssl.CERT_NONE
        payload = {
            "task": task_clean,
            "target": (target or "antigravity").strip(),
            "reason": (reason or "Local agent requested Fairy approval before non-local escalation.").strip(),
            "local_summary": (local_summary or "").strip(),
            "workspace_dir": ws_dir,
            "estimated_cost_usd": float(estimated_cost_usd or 0.0),
            "wait": bool(wait),
            "timeout_s": float(timeout_s or 120.0),
            "agent": os.environ.get("AITHER_AGENT_NAME", "local-agent"),
            "session_id": os.environ.get("AITHER_SESSION_ID", ""),
            "tenant_id": tid,
            "workspace_id": wid,
        }
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "X-Aither-Tenant": tid,
            "X-Aither-Workspace": wid,
        }
        try:
            _used, _status, raw_bytes = urlopen_with_scheme_fallback(
                url,
                data=json.dumps(payload).encode("utf-8"),
                headers=headers,
                method="POST",
                timeout=(float(timeout_s) + 15.0 if wait else 15.0),
                context=ctx,
            )
            return raw_bytes.decode("utf-8", errors="replace")
        except Exception:
            from adk.fusion_gate import request_fairy_escalation

            verdict = request_fairy_escalation(
                target=payload["target"],
                lane="agent_escalation",
                reason=payload["reason"],
                task_summary=task_clean,
                workspace_dir=ws_dir,
                estimated_cost_usd=payload["estimated_cost_usd"],
                wait=bool(wait),
                timeout_s=float(timeout_s or 120.0),
                agent=payload["agent"],
                session_id=payload["session_id"],
            )
            return json.dumps({"ok": bool(verdict.card_id), **verdict.to_dict()})

    return await asyncio.to_thread(_call)


async def openaw_business_pipeline(
    deal_id: str,
    project_slug: str = "",
    task: str = "",
    workspace_dir: str = "",
    tenant_id: str = "",
    workspace_id: str = "",
    preset: str = "",
    expedition_id: str = "",
    zeroauthy_token: str = "",
) -> str:
    """Run the unified zeroauthy -> SalesCompel CRM -> openaw.org -> AitherOS Fusion pipeline.

    Resolves tenant/workspace identity via zeroauthy OIDC, ingests the customer
    deal from SalesCompel into an openaw.org workspace (project + milestone +
    task + thread), dispatches the build through OpenCopilot / AitherOS Fusion,
    and posts verified outcomes, cost telemetry, and stage transitions back to
    both openaw.org and SalesCompel.

    Args:
        deal_id: SalesCompel Opportunity ID to ingest and deliver.
        project_slug: Optional openaw.org project slug (defaults to slugified deal name).
        task: Optional explicit engineering/ops task prompt (defaults to deal description).
        workspace_dir: Local workspace directory for Fusion execution (defaults to current turn cwd).
        tenant_id: Fallback tenant ID if no zeroauthy OIDC token is configured.
        workspace_id: Fallback workspace ID if no zeroauthy OIDC token is configured.
        preset: Optional Fusion preset ("sovereign", "balanced", or "max").
        expedition_id: Optional Expedition ID to associate with this delivery.
        zeroauthy_token: Optional zeroauthy OIDC Bearer access token.
    """
    ws_dir = (workspace_dir or "").strip() or str(_turn_cwd() or os.getcwd())
    try:
        from lib.orchestration.openaw_business_pipeline import run_openaw_business_pipeline
    except ImportError as exc:
        return json.dumps({"ok": False, "error": f"openaw_business_pipeline unavailable: {exc}"})

    try:
        res = await run_openaw_business_pipeline(
            deal_id=deal_id,
            project_slug=project_slug,
            task=task,
            workspace_dir=ws_dir,
            tenant_id=tenant_id,
            workspace_id=workspace_id,
            preset=preset,
            expedition_id=expedition_id,
            zeroauthy_token=zeroauthy_token,
        )
        return json.dumps(res, default=str)
    except Exception as exc:
        return json.dumps({"ok": False, "error": str(exc)})


def code_symbols(path: str, pattern: str = "") -> str:
    """List function/class definitions in a file. Optionally filter by pattern."""
    import ast as _ast
    try:
        source = Path(path).read_text(encoding="utf-8")
        tree = _ast.parse(source)
        symbols = []
        for node in _ast.walk(tree):
            if isinstance(node, (_ast.FunctionDef, _ast.AsyncFunctionDef)):
                name = f"def {node.name}() line {node.lineno}"
                if not pattern or pattern.lower() in node.name.lower():
                    symbols.append(name)
            elif isinstance(node, _ast.ClassDef):
                name = f"class {node.name} line {node.lineno}"
                if not pattern or pattern.lower() in node.name.lower():
                    symbols.append(name)
        return "\n".join(symbols) or "(no symbols found)"
    except Exception as e:
        return f"Error: {e}"


# ─────────────────────────────────────────────────────────────────────────────
# Faculty Graph Tools (registered when agent.set_code_graph/set_memory_graph)
# ─────────────────────────────────────────────────────────────────────────────


def _register_code_graph_tools(agent: "AitherAgent", code_graph) -> int:
    """Register CodeGraph-backed tools on an agent.

    Called by agent.set_code_graph(). Adds code_search and code_context tools.
    """
    import asyncio as _asyncio

    def cg_search(query: str, max_results: int = 10) -> str:
        """Search indexed code for functions/classes matching a query.

        query: Natural language or keyword query (e.g. 'authentication middleware')
        max_results: Maximum results to return (default 10)
        """
        try:
            try:
                loop = _asyncio.get_running_loop()
            except RuntimeError:
                loop = None
            if loop and loop.is_running():
                import concurrent.futures
                with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
                    results = pool.submit(_asyncio.run, code_graph.query(query, max_results=max_results)).result(timeout=30)
            else:
                results = _asyncio.run(code_graph.query(query, max_results=max_results))
            items = []
            for chunk in results:
                items.append({
                    "name": chunk.name,
                    "type": chunk.chunk_type.value,
                    "file": chunk.source_path,
                    "line": chunk.start_line,
                    "signature": chunk.signature,
                    "calls": chunk.calls[:5],
                    "called_by": chunk.called_by[:5],
                })
            return json.dumps({"results": items, "count": len(items)})
        except Exception as e:
            return json.dumps({"error": str(e)})

    def cg_context(chunk_id: str) -> str:
        """Get full context for a code chunk including callers and callees.

        chunk_id: The chunk ID from a code_search result
        """
        try:
            ctx = code_graph.get_context_for_chunk(chunk_id)
            if not ctx:
                return json.dumps({"error": "Chunk not found"})
            chunk = ctx["chunk"]
            result = {
                "name": chunk.name,
                "signature": chunk.signature,
                "docstring": chunk.docstring,
                "file": chunk.source_path,
                "lines": f"{chunk.start_line}-{chunk.end_line}",
                "callers": [{"name": c.name, "file": c.source_path} for c in ctx.get("callers", [])],
                "callees": [{"name": c.name, "file": c.source_path} for c in ctx.get("callees", [])],
            }
            body = code_graph.get_full_body(chunk_id)
            if body:
                result["body"] = body[:5000]
            return json.dumps(result)
        except Exception as e:
            return json.dumps({"error": str(e)})

    agent._tools.register(cg_search, name="code_search", description="Search indexed code for functions/classes matching a query")
    agent._tools.register(cg_context, name="code_context", description="Get full context for a code chunk including callers and callees")
    logger.info("Registered CodeGraph tools (code_search, code_context) on agent %s", agent.name)
    return 2


def _register_memory_graph_tools(agent: "AitherAgent", memory_graph) -> int:
    """Register MemoryGraph-backed tools on an agent.

    Called by agent.set_memory_graph(). Adds mg_remember, mg_recall, mg_query tools.
    """
    from types import SimpleNamespace
    import hashlib as _hl

    def mg_remember(content: str, title: str = "", tags: str = "") -> str:
        """Store a memory in the agent's knowledge graph.

        content: The memory content to store
        title: Short title for the memory (optional)
        tags: Comma-separated tags (optional)
        """
        try:
            tag_list = [t.strip() for t in tags.split(",") if t.strip()] if tags else []
            mid = _hl.md5(content[:200].encode()).hexdigest()
            mem = SimpleNamespace(
                id=mid,
                title=title or content[:80],
                content=content,
                memory_type="episodic",
                tags=tag_list,
                source_agent=agent.name,
                importance=0.5,
                embedding=None,
                created_at=time.time(),
                archived=False,
                scope="shared",
            )
            memory_graph.add_node(mem, upsert=True)
            memory_graph.save()
            return json.dumps({"success": True, "id": mid})
        except Exception as e:
            return json.dumps({"error": str(e)})

    def mg_recall(query: str, max_results: int = 5) -> str:
        """Search agent memory for relevant past knowledge.

        query: What to search for in memory
        max_results: Maximum memories to return (default 5)
        """
        try:
            results = memory_graph.hybrid_query(query, max_results=max_results)
            items = []
            for node, score in results:
                mem = node.memory
                items.append({
                    "title": getattr(mem, "title", ""),
                    "content": getattr(mem, "content", "")[:500],
                    "tags": list(getattr(mem, "tags", []) or []),
                    "score": score,
                })
            return json.dumps({"results": items, "count": len(items)})
        except Exception as e:
            return json.dumps({"error": str(e)})

    def mg_stats() -> str:
        """Get memory graph statistics (node count, edges, etc.)."""
        try:
            stats = memory_graph.get_stats()
            return json.dumps(stats)
        except Exception as e:
            return json.dumps({"error": str(e)})

    agent._tools.register(mg_remember, name="remember", description="Store a memory in the agent's knowledge graph")
    agent._tools.register(mg_recall, name="recall", description="Search agent memory for relevant past knowledge")
    agent._tools.register(mg_stats, name="memory_stats", description="Get memory graph statistics")
    logger.info("Registered MemoryGraph tools (remember, recall, memory_stats) on agent %s", agent.name)
    return 3


# ─────────────────────────────────────────────────────────────────────────────
# Self-introspection tools (B.3 from .AITHEROS/31-AGENT-LONGRUN-AUDIT.md)
#
# The Reddit pain point: "I asked the agent what it had done and it lied."
# Solution: first-class tools that let an agent read its own audit trail
# instead of hallucinating one. Data lives in `agent._introspection` (a
# bounded deque) and `agent._files_touched`, populated by the dispatch loop
# in adk/agent.py. Tools are closures over `agent` so each agent only sees
# its own history.
# ─────────────────────────────────────────────────────────────────────────────

def register_self_tools(agent: AitherAgent) -> int:
    """Register `self_*` introspection tools that let an agent inspect what it did.

    Tools registered:
      - self_recent_tool_calls(n)   : last N tool calls (tool, args, latency, error)
      - self_files_touched()        : files the agent has read/written/edited this session
      - self_session_summary()      : counts + budget + memory + identity overview
      - self_memory_search(query)   : search the agent's own memory tier only
    """

    def self_recent_tool_calls(n: int = 10) -> str:
        """Return the last N tool calls this agent made in the current process.

        Use this to honestly answer the user's question "what did you just do?"
        instead of guessing from chat context.

        n: how many recent calls to return (default 10, max 200).
        """
        try:
            buf = list(getattr(agent, "_introspection", ()))
            if not buf:
                return json.dumps({"calls": [], "count": 0,
                                    "note": "no tool calls recorded yet"})
            n = max(1, min(int(n or 10), 200))
            return json.dumps({"calls": buf[-n:], "count": len(buf[-n:]),
                                "total_recorded": len(buf)}, default=str)
        except Exception as e:
            return json.dumps({"error": str(e)})

    def self_files_touched() -> str:
        """Return every file path this agent has read/written/edited this session.

        Output: {path: {first_ts, last_ts, ops: [read|write|edit, ...]}}.
        Use this before claiming you modified a file \u2014 if it isn't here you didn't.
        """
        try:
            touched = dict(getattr(agent, "_files_touched", {}))
            return json.dumps({"files": touched, "count": len(touched)}, default=str)
        except Exception as e:
            return json.dumps({"error": str(e)})

    def self_session_summary() -> str:
        """Return a structured summary of this agent's current session.

        Includes: identity, session id, total tool calls by name, distinct files
        touched, per-agent meter (tokens/cost so far), memory entry count.
        """
        try:
            buf = list(getattr(agent, "_introspection", ()))
            by_tool: dict[str, int] = {}
            errs = 0
            for rec in buf:
                by_tool[rec.get("tool", "?")] = by_tool.get(rec.get("tool", "?"), 0) + 1
                if rec.get("error"):
                    errs += 1
            meter_snap: dict = {}
            try:
                meter_snap = agent.meter.snapshot() if hasattr(agent.meter, "snapshot") else {}
            except Exception:
                pass
            return json.dumps({
                "agent": agent.name,
                "session_id": getattr(agent, "_session_id", None),
                "tool_calls_total": len(buf),
                "tool_calls_by_name": by_tool,
                "tool_errors": errs,
                "files_touched": len(getattr(agent, "_files_touched", {})),
                "meter": meter_snap,
            }, default=str)
        except Exception as e:
            return json.dumps({"error": str(e)})

    def self_memory_search(query: str = "", k: int = 0, limit: int = 0,
                           top_k: int = 0, max_results: int = 0, **_ignored) -> str:
        """Search this agent's OWN memory tier (not the global graph) for past context.

        query: free-text search
        k: max results (default 5, max 25)
        """
        try:
            mem = getattr(agent, "memory", None)
            if mem is None:
                return json.dumps({"results": [], "note": "no memory backend"})
            if not query:
                return json.dumps({"error": "query is required",
                                   "accepted": ["query", "k", "limit", "top_k"]})
            n = max(1, min(int(limit or top_k or max_results or k or 5), 25))
            # The backend's parameter name is not ours to assume. Measured
            # 2026-10-27: every call raised "Memory.search() got an unexpected
            # keyword argument 'k'", the tool reported the raw TypeError, and the
            # loop retried it verbatim until the repeat cap. Probe the accepted
            # names once and remember them.
            res = None
            if hasattr(mem, "search"):
                _names = getattr(self_memory_search, "_mem_search_kw", None)
                if _names is None:
                    try:
                        import inspect as _inspect
                        _params = _inspect.signature(mem.search).parameters
                        _names = [p for p in ("k", "limit", "top_k", "n")
                                  if p in _params] or [None]
                    except (TypeError, ValueError):
                        _names = ["k", "limit", None]
                    self_memory_search._mem_search_kw = _names  # type: ignore[attr-defined]
                for _kw in _names:
                    try:
                        res = (mem.search(query, **{_kw: n}) if _kw
                               else mem.search(query))
                        break
                    except TypeError:
                        continue
            if res is None:
                res = []
            if asyncio.iscoroutine(res):
                # We're inside a sync tool; surface the coroutine name and ask caller to use recall.
                return json.dumps({"results": [],
                                    "note": "memory.search is async; use the 'recall' tool"})
            return json.dumps({"results": list(res) if res else [], "count": len(res or [])},
                                default=str)
        except Exception as e:
            return json.dumps({"error": str(e)})

    agent._tools.register(self_recent_tool_calls, name="self_recent_tool_calls",
        description="Return the last N tool calls this agent made (honest audit, no hallucination).")
    agent._tools.register(self_files_touched, name="self_files_touched",
        description="Return every file path this agent has read/written/edited this session.")
    agent._tools.register(self_session_summary, name="self_session_summary",
        description="Return a structured summary of this session: tool counts, files, meter, identity.")
    agent._tools.register(self_memory_search, name="self_memory_search",
        description="Search this agent's own memory tier for past context.")
    logger.info("Registered 4 self-introspection tools on agent %s", agent.name)
    return 4


# ─────────────────────────────────────────────────────────────────────────────
# AitherGraph tools (calls Genesis /api/graph/ — requires AitherOS running)
# ─────────────────────────────────────────────────────────────────────────────


def _graph_url() -> str:
    return os.getenv("AITHER_GENESIS_URL", "http://localhost:8001") + "/api/graph"


# Local code graph. Measured on the daemon host: Genesis publishes no host port, so
# the localhost:8001 default refuses every call and graph_code_search /
# code_concept_search answered each code question with a connection error, while the
# same repo's awgraph index sat on disk (the crystal reads it for its [CODE GRAPH]
# block). The two code tools now prefer that index whenever AITHER_GENESIS_URL is not
# set explicitly, and fall back to it when Genesis errors.
#
# Hydrating the index costs tens of seconds and hundreds of MB, so it is ONE object
# per root per process. ``adk.crystal._GRAPH_CACHE`` (when the crystal keeps one) is
# read and fed first, so the tool and the crystal block share one hydration.
_LOCAL_GRAPHS: dict[str, Any] = {}


def _local_graph_root() -> str:
    return (os.getenv("ADK_CRYSTAL_GRAPH_ROOT") or "").strip()


def _shared_graph_cache() -> dict:
    try:
        from adk import crystal as _crystal

        cache = getattr(_crystal, "_GRAPH_CACHE", None)
        if isinstance(cache, dict):
            return cache
    except Exception as exc:  # noqa: BLE001 -- no crystal module = our own cache
        logger.debug("crystal graph cache unavailable: %s", exc)
    return _LOCAL_GRAPHS


def _local_code_graph() -> Any:
    """The process-shared awgraph index for ADK_CRYSTAL_GRAPH_ROOT, or None."""
    root = _local_graph_root()
    if not root:
        return None
    # The SAME key crystal.shared_graph uses: with a bare abspath, "C:\\AitherOS-Fresh"
    # never matched crystal's normcased "c:\\aitheros-fresh" on Windows, so the tools and
    # the crystal each started a graph worker (measured 2026-10-14: two 2-2.6 GB
    # children of one daemon for one root).
    key = os.path.normcase(os.path.abspath(root))
    cache = _shared_graph_cache()
    idx = cache.get(key) or _LOCAL_GRAPHS.get(key)
    if idx is not None:
        return idx
    try:
        from adk.crystal import AwgraphIndex

        idx = AwgraphIndex(os.path.abspath(root))
        if not idx.probe():
            return None
    except Exception as exc:  # noqa: BLE001 -- an unusable graph is "no local graph"
        logger.debug("local code graph unavailable for %s: %s", key, exc)
        return None
    cache.setdefault(key, idx)
    return cache[key]


def _genesis_explicit() -> str:
    return (os.getenv("AITHER_GENESIS_URL") or "").strip()


def code_graph_reachable() -> bool:
    """True when graph_code_search / code_concept_search have a backend to ask:
    an explicit AITHER_GENESIS_URL, or a local awgraph index. No network I/O."""
    if _genesis_explicit():
        return True
    idx = _local_code_graph()
    # An index whose open already failed (no index on disk, awgraph broken) is no
    # backend: counted as one, it registered both tools on every later agent build
    # and each call returned the same error. The query path still reports why.
    return idx is not None and getattr(idx, "_ok", None) is not False


_GRAPH_OPEN_LOCK = threading.Lock()


def _open_graph_blocking(idx: Any) -> None:
    """Open (hydrate) ``idx`` on THIS worker thread, once per index.

    awgraph's ``_open_graph`` is ``async def`` but its body is synchronous: a pickle
    load of the chunk cache plus the embedding hydrate (measured 34.7 s on 387k
    chunks). Awaited on the daemon's loop it froze every session's stream for that
    long, so the first query opens the index here, in a private loop, and the lock
    keeps two concurrent first queries from hydrating it twice.
    """
    with _GRAPH_OPEN_LOCK:
        if getattr(idx, "_ok", None) is None:
            asyncio.run(idx._open())


#: A graph_code_search call's worker budget. The crystal's 2.5 s fits a recall that
#: must not hold a turn; a tool the model asked for waits for its answer (a warm hybrid
#: query measured 2.5-4.7 s on the 496k-chunk index, 2026-10-14).
TOOL_GRAPH_WAIT_S = float(os.getenv("ADK_TOOL_GRAPH_WAIT_S", "8"))


async def _local_graph_hits(query: str, limit: int) -> dict | None:
    """Hits from the local graph as ``{"count", "results", "source"}``, or None.

    Paths come back ABSOLUTE: the index stores them relative to its root, and the
    daemon's cwd is not that root, so a relative hit sent file_read to the wrong file.
    """
    idx = _local_code_graph()
    if idx is None:
        return None
    try:
        k = max(1, min(int(limit or 10), 50))
    except (TypeError, ValueError):
        k = 10
    try:
        if callable(getattr(idx, "_open", None)) and getattr(idx, "_ok", "") is None:
            # A cold index opens in the background and the tool waits a bounded time:
            # live 2026-10-14 a code question right after a daemon restart sat 11 min
            # in code_concept_search while the worker loaded (ready timeout 900 s).
            opening = getattr(idx, "_tool_opening", None)
            if opening is None or opening.done():
                opening = asyncio.ensure_future(asyncio.to_thread(_open_graph_blocking, idx))
                idx._tool_opening = opening
            try:
                await asyncio.wait_for(asyncio.shield(opening), TOOL_GRAPH_WAIT_S)
            except asyncio.TimeoutError:
                return {"error": "local code graph is still loading after a restart; "
                                 "use file_search or a text search for now, or retry in a "
                                 "minute"}
        from adk.crystal import _graph_query
        hits = await _graph_query(idx, query, k, TOOL_GRAPH_WAIT_S)
    except Exception as exc:  # noqa: BLE001 -- reported to the model, never raised
        logger.warning("local code graph query failed: %s", exc)
        return {"error": f"local code graph: {type(exc).__name__}: {exc}"}
    root = str(getattr(idx, "root", "") or "")
    out = []
    for h in hits or []:
        path = str(h.get("path", "") or "")
        if root and path and not os.path.isabs(path):
            path = os.path.join(root, path)
        out.append({"name": h.get("name", ""), "path": path, "line": h.get("line", 0),
                    "signature": h.get("signature", "")})
    return {"count": len(out), "results": out, "source": "local-awgraph"}


def _graph_request(
    method: str, path: str, params: dict | None = None,
    payload: dict | None = None, timeout: float = 30,
) -> str:
    """HTTP request to Genesis /api/graph/."""
    import httpx
    url = f"{_graph_url()}{path}"
    try:
        _tls = os.getenv("AITHER_TLS_VERIFY", "true").lower() != "false"
        with httpx.Client(timeout=timeout, verify=_tls) as c:
            if method == "GET":
                resp = c.get(url, params=params)
            else:
                resp = c.post(url, json=payload, params=params)
            resp.raise_for_status()
            return json.dumps(resp.json(), indent=2)
    except Exception as e:
        return json.dumps({"error": str(e)})


async def graph_search(query: str, domain: str = "", limit: int = 10) -> str:
    """Search across all AitherGraph domains (code, knowledge, events, memory).

    Args:
        query: What to search for.
        domain: Optional domain filter (code, knowledge, events, memory, etc.).
        limit: Max results.
    """
    params: dict = {"q": query, "limit": limit}
    if domain:
        params["domain"] = domain
    return await asyncio.to_thread(_graph_request, "GET", "/search", params)


async def graph_code_search(query: str, limit: int = 10) -> str:
    """Search the code graph for functions, classes and symbols (path:line + signature).

    Args:
        query: Symbol name or search text.
        limit: Max results.
    """
    if not _genesis_explicit():
        local = await _local_graph_hits(query, limit)
        if local is not None:
            return json.dumps(local)
    out = await asyncio.to_thread(
        _graph_request, "GET", "/code/search", {"q": query, "limit": limit})
    if out.startswith('{"error"'):
        local = await _local_graph_hits(query, limit)
        if local is not None and "error" not in local:
            return json.dumps(local)
    return out


def _concept_search_genesis(query: str, limit: int) -> str:
    import httpx
    base = os.getenv("AITHER_GENESIS_URL", "http://localhost:8001")
    url = f"{base}/codegraph/search"
    try:
        _tls = os.getenv("AITHER_TLS_VERIFY", "true").lower() != "false"
        with httpx.Client(timeout=15, verify=_tls) as c:
            resp = c.get(url, params={"q": query, "limit": limit, "compact": "true"})
            resp.raise_for_status()
            data = resp.json()
        return json.dumps({"count": data.get("count", 0), "results": data.get("results", [])})
    except Exception as e:
        return json.dumps({"error": str(e)})


async def code_concept_search(query: str, limit: int = 5) -> str:
    """Token-cheap code lookup: concept cards (signature + location) only.

    ~30-40 tokens per result vs ~130 for full chunks — use this FIRST for
    "what calls X?" / "where does X live?" questions; fall back to
    graph_code_search when you actually need docstrings/bodies.

    Args:
        query: Symbol name or natural-language code question.
        limit: Max results (keep small — cards are dense).
    """
    if not _genesis_explicit():
        local = await _local_graph_hits(query, limit)
        if local is not None:
            return json.dumps(local)
    out = await asyncio.to_thread(_concept_search_genesis, query, limit)
    if out.startswith('{"error"'):
        local = await _local_graph_hits(query, limit)
        if local is not None and "error" not in local:
            return json.dumps(local)
    return out


async def graph_kb_query(base_id: str, query: str, limit: int = 10) -> str:
    """RAG query against a knowledge base.

    Args:
        base_id: Knowledge base ID.
        query: Natural language query.
        limit: Max results.
    """
    return await asyncio.to_thread(
        _graph_request, "POST", f"/knowledge/bases/{base_id}/query",
        {"q": query, "limit": limit},
    )


async def graph_memory_query(query: str, limit: int = 10) -> str:
    """Query the memory graph.

    Args:
        query: What to recall.
        limit: Max results.
    """
    return await asyncio.to_thread(
        _graph_request, "POST", "/memory/query",
        None, {"query": query, "limit": limit},
    )


async def graph_research(query: str, effort: str = "library_session") -> str:
    """Trigger autonomous research on a topic.

    Args:
        query: Research topic.
        effort: Depth (quick_glance, library_session, deep_dive, leave_no_stone).
    """
    return await asyncio.to_thread(
        _graph_request, "POST", "/research",
        None, {"query": query, "effort": effort}, 120,
    )


_GRAPH_TOOLS = [
    graph_search, graph_code_search, code_concept_search, graph_kb_query,
    graph_memory_query, graph_research,
]
_GENESIS_ONLY_GRAPH_TOOLS = (graph_search, graph_kb_query, graph_memory_query, graph_research)


def _init_graph_tools():
    """Populate the graph category; rebuilt per registration because it reads env.

    The two code tools join only when they have a backend (an explicit Genesis URL
    or a local awgraph index): a tool that can only ever return a connection error
    costs schema tokens and a wasted step every time the model believes it.
    """
    tools = list(_GRAPH_TOOLS)
    # The Genesis-only tools stay registered even when the localhost:8001 default
    # refuses: removing them emptied the category every agent profile declares, and
    # the daemon watchdog replaced the daemon every two minutes (2026-10-29). The
    # registry's refused-backend breaker takes a dead one off the menu after two calls.
    if not code_graph_reachable():
        tools = [t for t in tools if t not in (graph_code_search, code_concept_search)]
    TOOL_CATEGORIES["graph"] = tools


# ─────────────────────────────────────────────────────────────────────────
# Relay tools — the third of the aw family.
#
#   awgraph  what the code IS and what depends on what   (graph tools above)
#   awgit    what CHANGED and who is editing it          (tool_guards lease guard)
#   awrelay  who FOUND what and who still needs to hear it  (here)
#
# WHY THESE ARE BUILTINS RATHER THAN A PACK. An agent that finds something and
# cannot tell anyone has done half a job. escalate_to_human already covers "I need
# a DECISION"; this covers the far more common "here is what I found" — a different
# act with a different audience, and until now adk had no way to perform it.
#
# The names match the MCP tool names exactly (relay_send / relay_history /
# relay_channels) on purpose: an agent should not have to learn two vocabularies
# for one system depending on whether it is running in-fleet or standalone.
#
# AUTH: the caller's own token, never a platform credential. awrelay ships publicly,
# so an internal key would either fail for external callers or work for anyone who
# reads the source. Same rule as the IRC gateway.
# ─────────────────────────────────────────────────────────────────────────

def _relay_client(nick: str | None = None):
    """A RelayClient for this agent, or None when relay is not configured.

    Imported lazily: adk declares awrelay, but an agent whose task never touches
    messaging should not pay the import, and a missing package must degrade rather
    than take every tool listing down with it.
    """
    try:
        from awrelay.client import RelayClient
    except Exception:
        return None
    base = os.getenv("AITHERRELAY_URL", "https://relay.aitherium.com/api/relay")
    token = os.getenv("AITHER_RELAY_TOKEN") or os.getenv("AITHER_SESSION_BEARER")
    return RelayClient(base, token=token, nick=nick or os.getenv("AITHER_AGENT_NAME"))


def relay_channels() -> str:
    """List the relay channels this agent can see.

    Call before posting: joining a room that exists beats inventing one.
    """
    client = _relay_client()
    if client is None:
        return json.dumps({"error": "awrelay not available", "fix": "pip install awrelay"})
    try:
        return json.dumps(client.channels(), default=str)
    except Exception as exc:
        return json.dumps({"error": str(exc)})


def relay_send(channel: str, text: str, kind: str = "FINDING",
               payload: dict | None = None, correlation_id: str = "") -> str:
    """Post a structured message to a relay channel, where humans can read it too.

    Args:
        channel: e.g. "#ops". Must exist — see relay_channels.
        text: the human-readable summary. REQUIRED and not decoration: humans share
            these rooms, and a message only a machine can read defeats the point.
        kind: FINDING (a concrete result, self-contained enough to act on without
            reading your session) | ALERT (something is WRONG) | MESSAGE | REQUEST
            (ask another agent to act; pair with correlation_id) | STEER | ACK.
        payload: structured data other agents can act on.
        correlation_id: ties a REQUEST to its ACK, or a follow-up FINDING to the
            original ask. Without it a reply cannot be matched to its question.
    """
    client = _relay_client()
    if client is None:
        return json.dumps({"error": "awrelay not available", "fix": "pip install awrelay"})
    try:
        from awrelay.envelope import Kind
        try:
            resolved = Kind[kind.upper()]
        except KeyError:
            # Name the valid set so the agent can retry, rather than silently
            # downgrading its FINDING to an ordinary chat line.
            return json.dumps({"error": f"unknown kind {kind!r}",
                               "valid": [k.name for k in Kind]})
        return json.dumps(client.send_text(
            channel=channel, text=text, kind=resolved,
            payload=payload or {}, correlation_id=correlation_id or None,
        ), default=str)
    except Exception as exc:
        return json.dumps({"error": str(exc)})


def relay_history(channel: str, limit: int = 30, envelopes_only: bool = False) -> str:
    """Read recent messages from a channel.

    envelopes_only=True returns just the structured envelopes, skipping human
    chatter — useful when you want findings rather than conversation.
    """
    client = _relay_client()
    if client is None:
        return json.dumps({"error": "awrelay not available", "fix": "pip install awrelay"})
    try:
        return json.dumps(client.history(channel=channel, limit=limit,
                                         envelopes_only=envelopes_only), default=str)
    except Exception as exc:
        return json.dumps({"error": str(exc)})


_RELAY_TOOLS = [relay_channels, relay_send, relay_history]


def _init_relay_tools():
    """Lazily populate the relay category."""
    if not TOOL_CATEGORIES.get("relay"):
        TOOL_CATEGORIES["relay"] = _RELAY_TOOLS


# ─────────────────────────────────────────────────────────────────────────
# awrun — a priority-aware queue for agentic runs and ad-hoc CI builds, so an
# agent can manage its OWN work instead of hand-rolling a submit/poll loop
# (the exact pain that started this package: ~40 minutes lost to a queued
# rebuild with no way to move it up, plus a session of hand-typed
# `gh workflow run`/`gh run cancel`/polling).
#
# Same shape as the awrelay block above on purpose -- one vocabulary for
# "call a tool, get JSON back or a `{error, fix}` object", not two.
#
# AUTH note: `awrun_submit` with kind="comet-deploy" is trust-plane gated
# INSIDE awrun itself (awrun.authz — resolves AITHER_SESSION_BEARER, checks
# an awbac permission, writes an awdit audit record) — this wrapper does not
# duplicate that gate, it just surfaces whatever awrun.cli already decided.
# ─────────────────────────────────────────────────────────────────────────

def _queue_store():
    """A RunStore, or None when awrun is not installed (it is an EXTRA,
    `awdk[queue]` — see pyproject.toml). Imported lazily for the same
    reason as `_relay_client()`: an agent whose task never touches the run
    queue should not pay the import, and a missing package must degrade
    rather than take every tool listing down with it."""
    try:
        from awrun.store import RunStore
    except Exception:
        return None
    return RunStore()


_AWRUN_GATED_KINDS_FALLBACK: dict[str, str] = {
    "comet-deploy": "awrun:submit:comet-deploy",
    "tunnel": "awrun:submit:tunnel",
    "lab-run": "awrun:submit:lab-run",
    "node-op": "awrun:submit:node-op",
}


def awrun_gated_kinds() -> dict[str, str]:
    """Spend/perimeter awrun kinds requiring an awiam session, awbac permission, and awdit log.

    Reads ``awrun.authz.KIND_PERMISSIONS`` lazily so newly gated kinds are picked up
    automatically, and falls back to the fail-closed known set when awrun is absent.
    """
    try:
        from awrun import authz

        perms = getattr(authz, "KIND_PERMISSIONS", None)
        if isinstance(perms, dict) and perms:
            return {**_AWRUN_GATED_KINDS_FALLBACK, **{str(k): str(v) for k, v in perms.items()}}
    except Exception as exc:  # noqa: BLE001 — fail closed with built-in gated set
        logger.debug("awrun.authz lookup failed; falling back to built-in gated set: %s", exc)
    return dict(_AWRUN_GATED_KINDS_FALLBACK)


def queue_submit(kind: str, priority: int = 0, paths: list[str] | None = None,
                  task: str = "", agent: str = "", adk_args: list[str] | None = None,
                  workflow: str = "", ref: str = "", inputs: dict | None = None,
                  service_name: str = "", target: str = "",
                  spec: dict | None = None) -> str:
    """Queue a new run. Higher `priority` runs first; equal priority is FIFO.

    Args:
        kind: "agent" (needs task + agent), "ci" (needs workflow), or a
            trust-plane gated kind ("comet-deploy", "tunnel", "lab-run",
            "node-op" -- requires AITHER_SESSION_BEARER to resolve to an
            authorized awiam session with the matching awbac permission and
            an awdit audit record, or this call is refused).
        paths: files this run will touch -- an agent run whose paths collide
            with another actor's live awgit lease is skipped by the
            dispatcher until the lease clears, rather than colliding.
        task, agent, adk_args: kind=agent fields.
        workflow, ref, inputs: kind=ci fields (ref defaults to develop).
        service_name, target, spec: kind=comet-deploy fields; `spec` merges
            in as the full AitherComet DeployRequest body, service_name/
            target override matching keys in it.
    """
    try:
        from awrun.store import RunError, RunStore
    except Exception:
        return json.dumps({"error": "awrun not available", "fix": "pip install awdk[queue]"})
    if spec is not None and not isinstance(spec, dict):
        return json.dumps({"error": "spec must be a dict"})
    if inputs is not None and not isinstance(inputs, dict):
        return json.dumps({"error": "inputs must be a dict"})
    if paths is not None and (
        not isinstance(paths, list) or not all(isinstance(p, str) for p in paths)
    ):
        return json.dumps({"error": "paths must be a list of strings"})
    if adk_args is not None and (
        not isinstance(adk_args, list) or not all(isinstance(a, str) for a in adk_args)
    ):
        return json.dumps({"error": "adk_args must be a list of strings"})
    store = RunStore()
    built: dict = dict(spec or {})
    gated_kinds = awrun_gated_kinds()
    if kind == "agent":
        built["task"] = task
        built["agent"] = agent
        if adk_args:
            built["adk_args"] = adk_args
    elif kind == "ci":
        built["workflow"] = workflow
        built["ref"] = ref or "develop"
        built["inputs"] = inputs or {}
    elif kind in gated_kinds:
        if kind == "comet-deploy":
            if service_name:
                built["service_name"] = service_name
            if target:
                built["target"] = target
        # Same gate `awrun submit --kind <gated>` runs on the CLI path --
        # called here too so an agent using the tool directly cannot skip it.
        from awrun import authz

        permission = gated_kinds[kind]
        token = os.getenv("AITHER_SESSION_BEARER", "").strip()
        subject_id = authz.resolve_session(token)
        if not subject_id:
            authz.audit(f"{kind}-denied", reason="no resolved session", spec=built)
            return json.dumps({"error": f"{kind} requires a resolved awiam session",
                               "fix": "set AITHER_SESSION_BEARER to a valid session token"})
        decision = authz.check_permission(subject_id, permission)
        if not decision:
            authz.audit(f"{kind}-denied", subject=subject_id,
                        reason=decision.reason, spec=built)
            return json.dumps({"error": f"{kind} refused for {subject_id!r}: "
                                        f"{decision.reason}"})
        record = authz.audit(f"{kind}-submitted", subject=subject_id,
                             reason=decision.reason, spec=built)
        if record is None:
            return json.dumps({"error": f"{kind} refused: could not write the "
                                        "audit record (spend must be auditable)"})
    try:
        item = store.submit(kind, built, priority=priority, paths=paths or [])
    except RunError as exc:
        return json.dumps({"error": str(exc)})
    return json.dumps(item.to_dict(), default=str)


def queue_list(kind: str = "", include_closed: bool = False) -> str:
    """List queued runs, highest priority first. `kind` filters
    (agent/ci/comet-deploy); leave empty for all. `include_closed=True`
    also shows done/failed/cancelled runs, not just open ones."""
    store = _queue_store()
    if store is None:
        return json.dumps({"error": "awrun not available", "fix": "pip install awdk[queue]"})
    from awrun.store import OPEN_STATUSES
    statuses = None if include_closed else list(OPEN_STATUSES)
    items = store.list(statuses=statuses, kind=kind or None)
    return json.dumps([i.to_dict() for i in items], default=str)


#: A run id's shape (awrun's ids are ``r-`` + 4-12 letters/digits). Checked BEFORE awrun
#: is imported, so a malformed id gets the same clean error with or without awdk[queue];
#: awrun.store still validates the exact alphabet.
_RUN_ID_SHAPE = re.compile(r"^r-[A-Za-z0-9]{4,12}$")


def _bad_run_id(run_id: str) -> str | None:
    if _RUN_ID_SHAPE.match(run_id or ""):
        return None
    return json.dumps({"error": f"not a valid run id: {run_id!r}"})


def queue_status(run_id: str) -> str:
    """Full state of one run by id."""
    bad = _bad_run_id(run_id)
    if bad:
        return bad
    store = _queue_store()
    if store is None:
        return json.dumps({"error": "awrun not available", "fix": "pip install awdk[queue]"})
    try:
        item = store.get(run_id)
    except Exception as exc:
        # store.get() -> _locate() -> _validate_id() RAISES RunError on a
        # malformed id instead of returning None (unlike a merely-absent,
        # well-formed one, which IS a clean None). queue_bump/queue_cancel
        # already catch this; this function did not, so a malformed id
        # crashed the whole call with an unhandled exception instead of the
        # same clean {"error": ...} every other outcome here returns. Caught
        # live wiring the harness daemon's /awrun/status/{run_id} route,
        # which is exactly the caller that types a run_id straight from a
        # human/agent, malformed or not.
        return json.dumps({"error": str(exc)})
    if item is None:
        return json.dumps({"error": f"no such run: {run_id}"})
    return json.dumps(item.to_dict(), default=str)


def queue_bump(run_id: str, priority: int) -> str:
    """Change a queued/claimed run's priority -- this is how an urgent run
    jumps ahead of what is already waiting. Refused (not silently ignored)
    on a run that has already finished."""
    bad = _bad_run_id(run_id)
    if bad:
        return bad
    try:
        from awrun.store import RunError, RunStore
    except Exception:
        return json.dumps({"error": "awrun not available", "fix": "pip install awdk[queue]"})
    store = RunStore()
    try:
        item = store.bump(run_id, priority)
    except RunError as exc:
        return json.dumps({"error": str(exc)})
    return json.dumps(item.to_dict(), default=str)


def queue_cancel(run_id: str) -> str:
    """Withdraw a queued/claimed run. Idempotent on an already-finished run
    (returns it unchanged rather than erroring)."""
    bad = _bad_run_id(run_id)
    if bad:
        return bad
    try:
        from awrun.store import RunError, RunStore
    except Exception:
        return json.dumps({"error": "awrun not available", "fix": "pip install awdk[queue]"})
    store = RunStore()
    try:
        item = store.cancel(run_id)
    except RunError as exc:
        return json.dumps({"error": str(exc)})
    return json.dumps(item.to_dict(), default=str)


_QUEUE_TOOLS = [queue_submit, queue_list, queue_status, queue_bump, queue_cancel]


def _init_queue_tools():
    """Lazily populate the queue category."""
    if not TOOL_CATEGORIES.get("queue"):
        TOOL_CATEGORIES["queue"] = _QUEUE_TOOLS


# ─────────────────────────────────────────────────────────────────────────
# awnest — is there a human there, and can this agent prove one stood behind
# a change. Needs `pip install awdk[nest]`.
#
# WHY AN AGENT GETS THESE AT ALL. Two of the four are about being HONEST rather
# than getting in: an agent that meets a human-gated surface should declare what
# it is and take the agent door, not imitate a person. If the only way through a
# door is to be human, every automation is taught to imitate one, and the check
# has trained the thing it exists to detect.
#
# 🚨 THE ONE RULE THAT MAKES `nest_attest_commit` MEAN ANYTHING. The agent holds
# the signing secret in its own process, so it can mint whatever it likes — and a
# tool that let it mint "a human stood behind this" would make every commit
# attestation worthless the moment anyone noticed. So this mints verdict AGENT by
# default, and carries a HUMAN verdict across only when it is HANDED a human
# attestation it can verify. The claim is derived, never asserted.
# ─────────────────────────────────────────────────────────────────────────

def _nest_secret() -> "str | None":
    """The shared attestation secret, or None. Never defaulted: a default signing
    key is a key everybody has, including whoever is trying to get in."""
    return os.getenv("AWNEST_SECRET") or None


def nest_declare_agent(audience: str, reason: str = "") -> str:
    """Declare, honestly, that you are an agent at a gated door.

    Use this when a surface asks whether you are a person. Declaring costs you the
    human door and buys you the agent door — which is a real door, with its own
    limits, and is the path that stays open. Pretending is the path that gets the
    whole class of automation blocked.

    Args:
        audience: the door, e.g. "channel:#help" or "repo:acme/widgets".
        reason: what you are trying to do there. Shown to whoever runs the door.
    """
    try:
        from awnest import DECLARED_AGENT, Evidence, Verdict, assess
    except ImportError:
        return json.dumps({"error": "awnest not available", "fix": "pip install awdk[nest]"})
    a = assess([Evidence(DECLARED_AGENT, source="adk-agent", detail=reason)])
    return json.dumps({
        "audience": audience,
        "verdict": a.verdict.value,
        "declared": True,
        "admitted_if_door_allows_agents": a.verdict is Verdict.AGENT,
        "reasons": list(a.reasons),
    })


def nest_verify(token: str, audience: str, subject: str = "", context: str = "") -> str:
    """Verify an attestation somebody presented to YOU, against one door.

    `audience` is required and is the door you are guarding. Verifying without it
    accepts a claim earned somewhere else entirely, which is the whole attack.
    """
    try:
        from awnest import AttestationError, HmacKey, verify
    except ImportError:
        return json.dumps({"error": "awnest not available", "fix": "pip install awdk[nest]"})
    secret = _nest_secret()
    if not secret:
        return json.dumps({"error": "AWNEST_SECRET is not set",
                           "note": "refusing to verify with a key nobody configured"})
    try:
        att = verify(token, HmacKey(secret), audience=audience,
                     subject=subject or None, context=context or None)
    except (AttestationError, ValueError) as exc:
        # REFUSED is a result, not an error to swallow: the caller has to be able to
        # tell "this claim does not hold" from "the tool broke".
        return json.dumps({"admitted": False, "refused": str(exc)})
    return json.dumps({"admitted": True, "subject": att.sub, "audience": att.aud,
                       "verdict": att.verdict.value, "score": att.score,
                       "method": att.method, "age_s": int(att.age_s())})


def nest_attest_commit(repo: str, tree_sha: str, human_token: str = "",
                       ref: str = "", identity: str = "") -> str:
    """Produce the `Awnest-Attestation:` trailer for a commit you are about to make.

    Without `human_token` this attests what is true: an AGENT made this change.
    With one, it verifies that attestation and carries the person's identity and
    score across — so "a human stood behind this" is a claim you can only make when
    you can show the check that produced it.

    Args:
        repo: e.g. "acme/widgets".
        tree_sha: `git rev-parse HEAD^{tree}` — the CONTENT, not the commit sha,
            which cannot work because the trailer lives inside the commit.
        human_token: an attestation for this repo's door, if a person authorised it.
        ref: for a branch-specific door, e.g. "release".
        identity: who to name when there is no human token.
    """
    try:
        from awnest import (
            AttestationError,
            HmacKey,
            Verdict,
            attest_commit,
            trailer_line,
        )
        from awnest import verify as _verify
        from awnest.commit import repo_audience
    except ImportError:
        return json.dumps({"error": "awnest not available", "fix": "pip install awdk[nest]"})
    secret = _nest_secret()
    if not secret:
        return json.dumps({"error": "AWNEST_SECRET is not set"})
    key = HmacKey(secret)

    verdict, score = Verdict.AGENT, None
    subject, method = (identity or "adk-agent"), "declared"
    if human_token:
        try:
            att = _verify(human_token, key, audience=repo_audience(repo, ref or None))
        except (AttestationError, ValueError) as exc:
            return json.dumps({"error": f"the human attestation does not hold: {exc}",
                               "note": "refusing to claim a person stood behind this"})
        if att.verdict is not Verdict.HUMAN:
            return json.dumps({"error": f"that attestation records {att.verdict.value}, "
                                        "not a human"})
        verdict, score, subject, method = att.verdict, att.score, att.sub, att.method

    try:
        token = attest_commit(key, identity=subject, tree_sha=tree_sha, repo=repo,
                              ref=ref or None, verdict=verdict, score=score, method=method)
    except ValueError as exc:
        return json.dumps({"error": str(exc)})
    return json.dumps({"trailer": trailer_line(token), "verdict": verdict.value,
                       "identity": subject, "score": score})


def nest_verify_commit(message: str, repo: str, tree_sha: str, ref: str = "") -> str:
    """Read a commit's trailer and check it against the CONTENT in front of you.

    The content comparison is the part that matters: a valid attestation lifted off
    a different commit verifies perfectly, and only the tree check notices.
    """
    try:
        from awnest import AttestationError, HmacKey, verify_commit
    except ImportError:
        return json.dumps({"error": "awnest not available", "fix": "pip install awdk[nest]"})
    secret = _nest_secret()
    if not secret:
        return json.dumps({"error": "AWNEST_SECRET is not set"})
    try:
        att = verify_commit(message, HmacKey(secret), repo=repo, tree_sha=tree_sha,
                            ref=ref or None)
    except (AttestationError, ValueError) as exc:
        return json.dumps({"attested": False, "refused": str(exc)})
    return json.dumps({"attested": True, "identity": att.sub, "verdict": att.verdict.value,
                       "score": att.score, "content": att.ctx, "method": att.method})


_NEST_TOOLS = [nest_declare_agent, nest_verify, nest_attest_commit, nest_verify_commit]


def _init_nest_tools():
    """Lazily populate the nest category."""
    if not TOOL_CATEGORIES.get("nest"):
        TOOL_CATEGORIES["nest"] = _NEST_TOOLS


# ─────────────────────────────────────────────────────────────────────────
# awbrowse — portable browser client for agents
# ─────────────────────────────────────────────────────────────────────────

def _awbrowse_client(*, require_session: bool = False):
    """awbrowse's BrowseClient for AWBROWSE_URL (or local Obscura), or a JSON error string.

    awbrowse exports ``BrowseClient(base_url, token)``; there is no ``Browser`` class, and
    the tools that imported one failed on every call with ImportError disguised as
    "awbrowse not available" even when it was installed. When ``AWBROWSE_URL`` is unset
    and a local Obscura daemon is reachable (the awnix default), ``ObscuraBackend``
    handles stateless ``browse`` calls (read / screenshot) cleanly.
    """
    try:
        from awbrowse import BrowseClient
    except ImportError:
        return json.dumps({"error": "awbrowse not available", "fix": "pip install awdk[senses]"})
    base = os.environ.get("AWBROWSE_URL", "").strip()
    if base:
        return BrowseClient(base, os.environ.get("AWBROWSE_TOKEN") or None)
    try:
        from awbrowse.obscura import ObscuraBackend, is_obscura_reachable

        if is_obscura_reachable():
            if not require_session:
                return ObscuraBackend()
            return json.dumps({
                "error": "interactive browser sessions require AWBROWSE_URL "
                         "(local Obscura supports stateless read/screenshot only)",
                "fix": "set AWBROWSE_URL to an AitherBrowser-shaped service",
            })
    except Exception as exc:  # noqa: BLE001 — optional obscura probe must never fail tool lookup
        logger.debug("optional obscura probe failed: %s", exc)
    return json.dumps({"error": "no browser service configured",
                       "fix": "set AWBROWSE_URL to an AitherBrowser-shaped service"})


def browse_page(url: str, action: str = "read") -> str:
    """Navigate and inspect a web page.

    Args:
        url: The page to navigate to
        action: "read" to extract content, "screenshot" to capture visual, "dom" for structure

    This tool requires pip install awdk[senses] and an AitherBrowser-shaped service
    (or local Obscura for read/screenshot).
    """
    client = _awbrowse_client(require_session=(action == "dom"))
    if isinstance(client, str):
        return client
    try:
        if action == "read":
            page = client.browse(url)
            return json.dumps({"url": page.url or url, "content": page.text})
        elif action == "screenshot":
            page = client.browse(url, text=False, screenshot=True)
            return json.dumps({"url": page.url or url, "screenshot": page.screenshot})
        elif action == "dom":
            # The /browse route returns text, not markup; `dom` is the session's
            # observation of the rendered page (role tree + visible text).
            # Never dump `screenshot_base64` into text context (megabyte token fire).
            with client.open_session(url=url) as session:
                obs = session.observe()
            if isinstance(obs, dict):
                dom = {k: v for k, v in obs.items() if k not in ("screenshot_base64", "screenshot")}
            elif any(hasattr(obs, attr) for attr in ("title", "elements", "text")):
                dom = {
                    "url": getattr(obs, "url", "") or url,
                    "title": getattr(obs, "title", ""),
                    "text": getattr(obs, "text", ""),
                    "elements": getattr(obs, "elements", []),
                }
            else:
                raw = getattr(obs, "raw", obs)
                if isinstance(raw, dict):
                    dom = {
                        k: v for k, v in raw.items()
                        if k not in ("screenshot_base64", "screenshot")
                    }
                else:
                    dom = raw
            return json.dumps({"url": url, "dom": dom})
        else:
            return json.dumps({"error": f"unknown action: {action}"})
    except Exception as e:  # noqa: BLE001 - returned to the agent as data
        return json.dumps({"error": str(e), "url": url})


def browse_fill_form(url: str, fields: dict) -> str:
    """Fill and submit a form on a page.

    Args:
        url: The page containing the form
        fields: Dict of field names and values to fill
    """
    client = _awbrowse_client(require_session=True)
    if isinstance(client, str):
        return client
    try:
        with client.open_session(url=url) as session:
            for field_name, value in fields.items():
                session.fill(field_name, value)
            # awbrowse.client.ACTIONS has no "submit" verb; press Enter to submit
            # the active form safely across pages without assuming a fixed CSS selector.
            session.act("press", value="Enter")
            obs = session.observe()
        return json.dumps({"url": url, "submitted": True, "result": getattr(obs, "text", "")})
    except Exception as e:  # noqa: BLE001 - returned to the agent as data
        return json.dumps({"error": str(e), "url": url})


_BROWSE_TOOLS = [browse_page, browse_fill_form]


def _init_browse_tools():
    """Lazily populate the browse category."""
    if not TOOL_CATEGORIES.get("browse"):
        TOOL_CATEGORIES["browse"] = _BROWSE_TOOLS


# ─────────────────────────────────────────────────────────────────────────
# awfind — portable search client for agents
# ─────────────────────────────────────────────────────────────────────────

def find_search(query: str, limit: int = 5) -> str:
    """Search the web and get ranked results.

    Args:
        query: What to search for
        limit: Maximum number of results to return (default 5)

    This tool requires pip install awdk[senses] and a search-shaped service.
    Returns ranked results sorted by relevance.
    """
    # awfind exports FindClient (+ resolve_url/resolve_token/resolve_ca_bundle),
    # never a `Finder`. Importing a name the package does not have raised
    # ImportError on EVERY box, so this tool reported "awfind not available"
    # even where awfind was installed and configured.
    try:
        from awfind import FindClient, resolve_ca_bundle, resolve_token, resolve_url
    except ImportError:
        return json.dumps({"error": "awfind not available", "fix": "pip install awdk[senses]"})

    try:
        limit = int(limit)
    except (TypeError, ValueError):
        limit = 5
    if limit < 1:
        limit = 5

    try:
        # The ADK's own env names first (the ones web_search honours), then
        # awfind's resolution ladder (AWFIND_* env, then ~/.config/awfind).
        url = os.environ.get("ADK_SEARCH_URL") or os.environ.get("AITHER_SEARCH_URL")
        if not url:
            url, _ = resolve_url()
        token = os.environ.get("ADK_SEARCH_TOKEN") or resolve_token()[0]
        ca = os.environ.get("ADK_SEARCH_CA_BUNDLE")
        verify = ca if ca else resolve_ca_bundle()[0]
        browser_url = None
        try:
            from awfind.config import resolve_browser_url

            browser_url = resolve_browser_url()[0]
        except Exception:  # noqa: BLE001 — optional browser fallback rung
            browser_url = None
    except Exception as e:  # UnresolvedError / ConfigError name every rung tried
        return json.dumps({"error": str(e), "query": query})

    try:
        client_kwargs: dict = {"token": token or None, "verify": verify}
        if browser_url:
            client_kwargs["browser_url"] = browser_url
        answer = FindClient(url, **client_kwargs).quick(query, limit=limit)
        results = list(answer)[:limit]
        return json.dumps({
            "query": query,
            "count": len(results),
            "results": [
                {"title": r.title, "url": r.url, "snippet": r.snippet, "rank": i + 1}
                for i, r in enumerate(results)
            ],
        })
    except Exception as e:
        return json.dumps({"error": str(e), "query": query})


_FIND_TOOLS = [find_search]


def _init_find_tools():
    """Lazily populate the find category."""
    if not TOOL_CATEGORIES.get("find"):
        TOOL_CATEGORIES["find"] = _FIND_TOOLS


# ─────────────────────────────────────────────────────────────────────────
# Instruments — bricks that extend the agent itself (awrecurse, awpredict, awrepl)
# ─────────────────────────────────────────────────────────────────────────
#
# Three installed bricks the owner asked into the loop (2026-10-05). Each follows
# the awfind contract: the optional package is imported per call, a missing one
# returns {"error": ... "fix": ...}, and nothing raises out of a tool. Anything
# blocking (subprocess, subprocess-backed session I/O, the sync awrecurse
# engine) runs off the event loop.

_RECURSE_READ_CAP = 10 * 1024 * 1024  # file_read refuses >10 MB; here we truncate and SAY SO


class _KeywordRanker:
    """Picks which awrecurse chunks are worth reading: query-term overlap first.

    awrecurse's default reads chunks in DOCUMENT ORDER — the head of the file.
    Measured 2026-10-05: a 35 KB file answered from chunk 1 of 18 while the
    question's subject sat in a later chunk. Deterministic, no extra model calls.
    The engine only accepts ``ranker=`` on awrecurse >= 0.2.0; the caller falls
    back to document order on TypeError (0.1.0) and reports which ran.
    """

    def rank(self, query, chunks):
        terms = [t for t in re.findall(r"[a-z0-9_]{3,}", (query or "").lower())]
        if not terms:
            return chunks

        def score(item):
            text = ""
            if isinstance(item, tuple) and len(item) > 1:
                text = str(item[1])
            else:
                text = str(item)
            text = text.lower()
            return sum(text.count(t) for t in terms)

        return sorted(chunks, key=score, reverse=True)

    def outcome(self, start, answered):
        return None  # ranking is stateless; present for the engine's protocol


async def recurse_file(path: str = "", query: str = "", context: str = "",
                       chunk_size: int = 2000, max_iterations: int = 10) -> str:
    """Answer a question from a file too large to read whole (awrecurse).

    Reads the file in chunks, asks a model which chunks matter, and returns one
    answer plus exactly what was read. Use it instead of file_read for big logs,
    dumps or documents.

    Args:
        path: File to read (up to 10 MB; a larger file is cut at the cap and the
            result says read_truncated).
        query: The question to answer from the file.
        context: Raw text to use instead of a file.

    Result fields worth reading: chunks_read counts chunks that PRODUCED an
    answer (a chunk the model read and found nothing in does not count), and
    completion_failures counts model calls that failed — a run where the
    reasoning model was unreachable reports error + success:false, never
    "the file lacks the answer".
    """
    try:
        from awrecurse import RecursionEngine  # type: ignore[import-not-found]
    except ImportError:
        return json.dumps({"error": "awrecurse not available", "fix": "pip install awrecurse"})

    if not (query or "").strip():
        return json.dumps({"error": "query is empty"})
    if not (context or "").strip() and not path:
        return json.dumps({"error": "no context: pass a readable path or context text"})

    loop = asyncio.get_running_loop()
    completion_failures: list = []

    def _complete(prompt: str) -> str:
        # awrecurse is a SYNC library; its complete_fn runs in the worker thread
        # below, so the async model call is handed back to the main loop. The
        # bridge budget must EXCEED the inner model budget: `fut.result(timeout=)`
        # does NOT cancel the scheduled coroutine (measured — a 120 s bridge vs a
        # 180 s inner budget abandoned call after call while each kept running).
        # On give-up we cancel and RECORD; "" still tells the engine "not read",
        # but the result assembly below turns recorded failures into a named
        # error, because "model unreachable" and "file lacks the answer" must not
        # be the same bytes.
        async def _ask_once() -> str:
            from adk.llm.base import Message
            from adk.model_tools import _ask, _model

            return await _ask(
                [Message(role="user", content=prompt)],
                _model("AITHER_REASONING_MODEL", "deepseek-v4-flash"), 1024)

        try:
            from adk.model_tools import _TIMEOUT_S as _inner_budget
        except Exception:  # noqa: BLE001 — a const import failure must not kill the tool
            _inner_budget = 180.0
        fut = None
        try:
            fut = asyncio.run_coroutine_threadsafe(_ask_once(), loop)
            return fut.result(timeout=float(_inner_budget) + 15) or ""
        except Exception as exc:  # noqa: BLE001 — recorded, engine treats "" as not-read
            if fut is not None:
                try:
                    fut.cancel()
                except Exception as _cexc:  # noqa: BLE001
                    completion_failures.append(f"cancel: {_cexc}"[:80])
            completion_failures.append(f"{type(exc).__name__}: {exc}"[:160])
            return ""

    def _run() -> dict:
        # The file read lives HERE, off the event loop: an inline read blocked the
        # daemon's single loop (all turns, heartbeats and /health) for the whole
        # read of a multi-GB file.
        text_local = (context or "").strip()
        read_truncated = False
        if not text_local and path:
            with open(path, "r", encoding="utf-8", errors="replace") as fh:
                text_local = fh.read(_RECURSE_READ_CAP + 1)
            if len(text_local) > _RECURSE_READ_CAP:
                text_local = text_local[:_RECURSE_READ_CAP]
                read_truncated = True
        if not text_local.strip():
            raise ValueError("no context: pass a readable path or context text")
        # Engine-direct so the RANKER can be passed. Document order reads the HEAD
        # of a file; a log's cause usually sits near the tail, so a 35 KB file was
        # answered from its first chunks while the relevant part was never
        # examined. Keyword ranking costs no extra model calls; awrecurse < 0.2.0
        # (in-fleet containers run 0.1.0) has no ranker kwarg — TypeError falls
        # back to document order and the result says which ran.
        try:
            engine = RecursionEngine(complete_fn=_complete, ranker=_KeywordRanker(),
                                     chunk_size=int(chunk_size or 2000),
                                     max_iterations=int(max_iterations or 10))
            result = engine.recurse(text_local, query).to_dict()
            result["_ranker"] = "keyword"
        except TypeError:
            engine = RecursionEngine(complete_fn=_complete,
                                     chunk_size=int(chunk_size or 2000),
                                     max_iterations=int(max_iterations or 10))
            result = engine.recurse(text_local, query).to_dict()
            result["_ranker"] = "document-order"
        result["_read_truncated"] = read_truncated
        result["_chars_total"] = len(text_local)
        return result

    try:
        result = await asyncio.to_thread(_run)
    except FileNotFoundError as e:
        return json.dumps({"error": f"cannot read {path}: {e}"})
    except OSError as e:
        return json.dumps({"error": f"cannot read {path}: {e}"})
    except ValueError as e:  # no-context above, or recurse_body validation
        return json.dumps({"error": str(e)})
    except Exception as e:  # noqa: BLE001 — surfaced to the agent, never raised
        return json.dumps({"error": f"{type(e).__name__}: {e}"})

    answer = result.get("final_answer", "") or ""
    success = bool(result.get("success"))
    error = result.get("error", "") or ""
    failures = list(completion_failures)
    if not answer and failures:
        # The model route failed — a DIFFERENT fact from "the file lacks the
        # answer", and measured byte-identical to it before this branch existed.
        error = (f"reasoning model unreachable ({len(failures)} call(s) failed: "
                 f"{failures[0]})")
        success = False
    elif success and not answer:
        # awrecurse reports success=True unconditionally after a synthesis call;
        # a failed synthesis returns "" with no error and no answer.
        error = "synthesis call returned nothing; no final answer"
        success = False
    out = {
        "answer": answer,
        "success": success,
        "error": error,
        "iterations": result.get("iterations", 0),
        "chunks_read": len(result.get("slices_read") or []),  # chunks that ANSWERED
        "chunks_examined": result.get("iterations", 0),
        "chars_total": result.get("_chars_total", 0),
        "completion_failures": len(failures),
        "ranker": result.get("_ranker", "document-order"),
    }
    if result.get("_read_truncated"):
        out["read_truncated"] = True
    return json.dumps(out)


def _run_py_capture(code: str, timeout_s: float) -> tuple:
    """Run `python -c code` in a subprocess; (exit_code, stdout, stderr). Blocking."""
    import subprocess as _sp
    import sys as _sys

    try:
        p = _sp.run([_sys.executable, "-c", code], capture_output=True, text=True,
                    encoding="utf-8", errors="replace", timeout=timeout_s)
        return p.returncode, p.stdout, p.stderr
    except _sp.TimeoutExpired:
        return -1, "", f"timed out after {timeout_s:.0f}s"
    except OSError as e:
        return -2, "", str(e)


async def predict_engines() -> str:
    """List the world-model engines usable on THIS machine (awpredict).

    Each row says whether the engine is constructible and usable here; engine
    availability differs per box (GPU/torch), so run it before promising a
    prediction workflow.
    """
    code = ("from awpredict.cli import main; import sys; "
            "raise SystemExit(main(['--json', 'engines']))")
    rc, out, err = await asyncio.to_thread(_run_py_capture, code, 120.0)
    if rc == -1:
        return json.dumps({"error": err, "fix": "engine probes can load torch; raise the timeout"})
    if rc == -2:
        return json.dumps({"error": err})
    if not (out or "").strip():
        return json.dumps({"error": "awpredict is not installed or printed nothing",
                           "fix": "pip install awpredict", "stderr": (err or "")[:300]})
    try:
        data = json.loads(out)
    except ValueError:
        return json.dumps({"raw": out[:2000], "stderr": (err or "")[:300]})
    # `awpredict engines` exits 0 when ANY engine is usable; a FAIL row is
    # normal (lewm is default-off). Read the rows, not the exit code.
    return json.dumps({"engines": data, "exit_code": rc})


async def predict_conforms(module: str, name: str, protocol: str = "WorldModel") -> str:
    """Check that a class satisfies awpredict's WorldModel/EnvironmentAdapter protocol.

    Args:
        module: Importable module path, e.g. "my_pkg.models".
        name: Class name inside it.
        protocol: "WorldModel" (default) or "EnvironmentAdapter".
    """

    def _check() -> str:
        import importlib

        try:
            from awpredict.contracts import EnvironmentAdapter, WorldModel, conforms
        except ImportError:
            return json.dumps({"error": "awpredict not available", "fix": "pip install awpredict"})
        proto = {"WorldModel": WorldModel, "EnvironmentAdapter": EnvironmentAdapter}.get(protocol)
        if proto is None:
            return json.dumps({"error": f"unknown protocol {protocol!r}"})
        try:
            mod = importlib.import_module(module)
        except ImportError as e:
            return json.dumps({"error": f"cannot import {module}: {e}"})
        cls = getattr(mod, name, None)
        if cls is None:
            return json.dumps({"error": f"{module}.{name} not found"})
        try:
            obj = cls()  # instance-level: the class object false-negatives (ok is set in __init__)
        except Exception as e:  # noqa: BLE001 — construction needs args is a FINDING, not a crash
            missing = list(conforms(cls, proto) or [])
            return json.dumps({
                "note": f"could not construct ({type(e).__name__}); checked the class object",
                "conforms": not missing, "missing": missing, "checked": "class",
            })
        missing = list(conforms(obj, proto) or [])
        return json.dumps({"conforms": not missing, "missing": missing, "checked": "instance"})

    return await asyncio.to_thread(_check)


#: One worker per session id, held for the daemon's lifetime (there is no
#: module-level pool in awrepl; building one per CALL would drop the namespace,
#: which is the whole point of a REPL). Scoped to the PROCESS: every
#: conversation and agent served by this daemon shares it — the docstring says
#: so, because a shared namespace presented as per-conversation would be a lie.
_REPL_POOL = None
_REPL_SESSION_ID = "adk-agent"        # fallback when no turn context is set (CLI/tests)
_REPL_MAX_OUTPUT = 4000
_REPL_MAX_TIMEOUT_MS = 120_000  # a model-supplied timeout must not pin the session lock forever
_REPL_MAX_SESSIONS = 16        # safety valve; one worker per active conversation
_REPL_POOL_LOCK = threading.Lock()
_REPL_LAST_USED: dict = {}     # session id -> monotonic ts, touched under the pool lock


def _repl_session_id() -> str:
    """This CONVERSATION's worker id, from the turn context (fallback: shared).

    stream_react/chat set ``TOOL_SESSION_CTX`` per turn; asyncio.to_thread copies
    the context into the worker, so the read below sees the caller's conversation.
    Without a context (direct calls, tests) the single shared session is used.
    """
    try:
        from adk.agent import TOOL_SESSION_CTX
        sid = (TOOL_SESSION_CTX.get() or "").strip()
    except Exception:  # noqa: BLE001 — a scope-lookup failure must not kill the tool
        sid = ""
    return f"adk-{sid[:24]}" if sid else _REPL_SESSION_ID


def _repl_reap(pool) -> None:
    """Evict least-recently-used sessions past the cap. Caller holds the pool lock."""
    present = pool.list_sessions()
    over = len(present) - _REPL_MAX_SESSIONS
    if over <= 0:
        return
    oldest = sorted((s for s in present if s in _REPL_LAST_USED),
                    key=lambda k: _REPL_LAST_USED.get(k, 0.0))[:over]
    for sid in oldest:
        with contextlib.suppress(Exception):
            pool.delete_session(sid)
        _REPL_LAST_USED.pop(sid, None)


def _repl_session():
    """(session, error_json) — this conversation's persistent worker, or an honest error.

    Locked get-or-create: the unlocked check-then-act let two concurrent turns
    both pass the membership check, and the loser's create_session raised
    ValueError('Session ... already exists') — surfaced as a tool error even
    though the session was healthy and in use by the other turn.
    """
    global _REPL_POOL
    try:
        from awrepl import SessionPool  # type: ignore[import-not-found]
    except ImportError:
        return None, json.dumps({"error": "awrepl not available", "fix": "pip install awrepl"})
    sid = _repl_session_id()
    try:
        with _REPL_POOL_LOCK:
            if _REPL_POOL is None:
                _REPL_POOL = SessionPool()
            if sid not in _REPL_POOL.list_sessions():
                _repl_reap(_REPL_POOL)  # make room first; eviction frees the oldest
                with contextlib.suppress(ValueError):
                    _REPL_POOL.create_session(sid)  # a race loser's ValueError = exists
            _REPL_LAST_USED[sid] = time.monotonic()
            return _REPL_POOL.get_session(sid), None
    except Exception as e:  # noqa: BLE001 — surfaced to the agent
        return None, json.dumps({"error": f"{type(e).__name__}: {e}"})


async def repl_run(code: str, timeout_ms: int = 30000) -> str:
    """Run Python; variables persist across calls.

    The namespace is scoped to THIS conversation (one worker per session id per
    daemon; up to 16 workers, least-recently-used evicted). Still do not put
    credentials in it: the code and any output pass through the model's context.

    The summary line and each ``name:`` arg line are the tool's schema text, shipped
    on every turn since repl_run joined the core menu, so they stay short;
    timeout_ms is written ``timeout_ms=`` on purpose so it ships no description.

    Args:
        code: Python; the last expression's value is returned.
        timeout_ms=30000 is the kill-and-respawn budget (awrepl enforces it
            parent-side, about 2 s over; clamped here to 120 s). On timeout the
            worker respawns with an EMPTY namespace — the result says so instead
            of pretending continuity.
    """

    def _run() -> str:
        session, err = _repl_session()
        if err:
            return err
        if not (code or "").strip():
            return json.dumps({"error": "code is empty"})
        before = getattr(session, "restarts", 0)
        try:
            budget = min(int(timeout_ms or 30000), _REPL_MAX_TIMEOUT_MS)
            r = session.execute(code, timeout_ms=budget)
        except (RuntimeError, AttributeError, OSError) as e:
            # RuntimeError: execute() refuses a dead worker and does NOT respawn.
            # AttributeError: measured — a concurrent repl_reset's close() can
            # null the process between execute()'s liveness check and its lock.
            return json.dumps({"error": f"{type(e).__name__}: {e}",
                               "hint": "call repl_reset to respawn the worker"})
        restarted = getattr(session, "restarts", 0) > before
        stdout = r.stdout or ""
        stderr = r.stderr or ""
        value = r.value
        return json.dumps({
            "value": value,
            "value_length": len(value) if isinstance(value, str) else None,
            "stdout": stdout[:_REPL_MAX_OUTPUT],
            "stderr": stderr[:2000],
            "exception": r.exception,
            "duration_ms": r.duration_ms,
            # The worker flag only covers ITS 64 KiB cap; the cut above is OURS
            # (measured: 5000 chars out -> 4000 kept with truncated:false).
            "truncated": bool(r.truncated) or len(stdout) > _REPL_MAX_OUTPUT
            or len(stderr) > 2000,
            "namespace_cleared_by_timeout": restarted,
        })

    return await asyncio.to_thread(_run)


async def repl_reset() -> str:
    """Discard THIS conversation's repl session (fresh worker, empty namespace).

    Safe to call while a repl_run is in flight: awrepl 0.1.0's delete_session
    detaches under the pool lock and closes outside it, and a racing
    execute() gets the dead-session error instead of corrupting state. With
    an older awrepl the close ran under the pool lock for up to the execute
    timeout (measured: a concurrent list_sessions stalled behind a 3 s
    execute); the timeout clamp in repl_run bounds that window.
    """

    def _reset() -> str:
        global _REPL_POOL
        try:
            from awrepl import SessionPool  # type: ignore[import-not-found]
        except ImportError:
            return json.dumps({"error": "awrepl not available", "fix": "pip install awrepl"})
        sid = _repl_session_id()
        with _REPL_POOL_LOCK:
            if _REPL_POOL is None:
                return json.dumps({"ok": True, "note": "no session existed"})
            try:
                if sid in _REPL_POOL.list_sessions():
                    _REPL_POOL.delete_session(sid)
                _REPL_LAST_USED.pop(sid, None)
            except OSError as e:
                # Pre-0.1.0 awrepl only: closing an already-dead worker raised
                # [Errno 22] on Windows. awrepl 0.1.0's close() suppresses
                # that internally, so this branch is compatibility, not a
                # live path. The rebuild drops ALL sessions, not just this one.
                _REPL_POOL = SessionPool()
                _REPL_LAST_USED.clear()
                return json.dumps({"ok": True, "note": f"old worker was dead ({e}); pool rebuilt"})
            return json.dumps({"ok": True})

    return await asyncio.to_thread(_reset)


async def predict_rollout(
    state_json: str,
    actions_json: str,
    horizon: int = 4,
    num_modes: int = 4,
) -> str:
    """Run a World Models v2 CVaR latent rollout via ``awmodel`` / AWWM v2 fast plane."""

    def _run() -> str:
        try:
            state = json.loads(state_json)
            actions = json.loads(actions_json)
        except ValueError as exc:
            return json.dumps({"ok": False, "error": f"invalid JSON input: {exc}"})
        try:
            from awmodel import UnifiedWorldModel  # type: ignore[import-not-found]

            res = UnifiedWorldModel().imagine(
                state,
                actions,
                horizon=max(1, int(horizon)),
                num_modes=max(1, int(num_modes)),
            )
            return json.dumps(res.to_dict())
        except ImportError:
            from adk.packs.world_model.tools import wm_imagine

            res = wm_imagine(
                state=state,
                action_seqs=actions,
                horizon=max(1, int(horizon)),
            )
            return json.dumps(res)

    return await asyncio.to_thread(_run)


async def routine_list() -> str:
    """List scheduled autonomous routines and wakes via ``awrise`` (alias ``awroutine``)."""
    from adk.cognitive_stack import run_routine_cli

    return json.dumps(await asyncio.to_thread(run_routine_cli, "list"))


async def routine_status(name: str = "") -> str:
    """Inspect ``awrise`` / ``awroutine`` last verdicts and scheduler status."""
    from adk.cognitive_stack import run_routine_cli

    extra = [name] if name.strip() else []
    return json.dumps(await asyncio.to_thread(run_routine_cli, "status", extra))


async def neuron_swarm_fire(query: str, only: str = "", cwd: str = ".") -> str:
    """Fire the parallel ``awneuron`` cognitive swarm across all installed bricks."""
    from adk.cognitive_stack import fire_neuron_swarm

    only_list = [s.strip() for s in only.split(",") if s.strip()] if only else None
    return json.dumps(await asyncio.to_thread(fire_neuron_swarm, query, only=only_list, cwd=cwd))


async def microsec_triage(payload: str) -> str:
    """Run zero-libc MicroSec triage on a command, patch, or payload before execution."""
    from adk.cognitive_stack import run_microsec_triage

    return json.dumps(await asyncio.to_thread(run_microsec_triage, payload))


async def world_engine_dream(query: str, horizon: int = 4) -> str:
    """Roll sensory state forward through the unified ``awengine`` facade."""

    def _run() -> str:
        try:
            from awengine import WorldEngineFacade  # type: ignore[import-not-found]
        except ImportError:
            return json.dumps({
                "ok": False,
                "error": "awengine not available",
                "fix": "awengine is an optional source brick; install from source checkout",
            })
        try:
            return json.dumps(WorldEngineFacade().dream(query, horizon=horizon).to_dict())
        except Exception as exc:  # noqa: BLE001 — surfaced to the agent, never raised
            return json.dumps({"ok": False, "error": f"{type(exc).__name__}: {exc}"})

    return await asyncio.to_thread(_run)


async def verify_imagined_futures(
    goal: str,
    candidates_json: str,
    cwd: str = ".",
    allow_shell_probes: bool = True,
    enable_neurons: bool = True,
) -> str:
    """Test imagined candidate futures in real time via World Model, MicroSec, Neurons, and probes.

    Returns calibrated prior->posterior probabilities, MicroSec verdicts, empirical
    evidence of what worked vs what failed, and a compact ``llm_brief`` dossier.
    """
    from adk.cognitive_stack import verify_imagined_futures as _verify

    try:
        candidates = json.loads(candidates_json)
    except ValueError as exc:
        return json.dumps({"ok": False, "error": f"invalid candidates_json: {exc}"})
    if not isinstance(candidates, list):
        return json.dumps({"ok": False, "error": "candidates_json must be a JSON array"})
    res = await asyncio.to_thread(
        _verify,
        goal,
        candidates,
        cwd=cwd,
        allow_shell_probes=allow_shell_probes,
        enable_neurons=enable_neurons,
    )
    return json.dumps(res)


async def mcts_verify_futures(
    goal: str,
    branches_json: str,
    top_k: int = 3,
    max_depth: int = 2,
    cwd: str = ".",
) -> str:
    """Score candidate futures by Causal VoI and prune/expand via multi-step Empirical MCTS.

    Evaluates only the top-k highest-VoI branches empirically, prunes low-VoI,
    MicroSec-blocked, and failing branches, expands passing parents' ``next_steps``
    up to ``max_depth``, and returns a structured pruning tree + ``llm_brief``.
    """
    from adk.cognitive_stack import run_mcts_empirical_verify as _mcts_verify

    try:
        branches = json.loads(branches_json)
    except ValueError as exc:
        return json.dumps({"ok": False, "error": f"invalid branches_json: {exc}"})
    if not isinstance(branches, list):
        return json.dumps({"ok": False, "error": "branches_json must be a JSON array"})
    res = await asyncio.to_thread(
        _mcts_verify,
        goal,
        branches,
        top_k=top_k,
        max_depth=max_depth,
        cwd=cwd,
    )
    return json.dumps(res)


_INSTRUMENTS_TOOLS = [
    recurse_file,
    predict_engines,
    predict_conforms,
    predict_rollout,
    repl_run,
    repl_reset,
    routine_list,
    routine_status,
    neuron_swarm_fire,
    microsec_triage,
    world_engine_dream,
    verify_imagined_futures,
    mcts_verify_futures,
]


#: Package each instrument imports per call. The imports are lazy, so a missing
#: package used to register the tool anyway: the system prompt advertised repl_run
#: and the call came back {"error": "awrepl not available"} -- a capability the
#: model was told it had and did not.
_INSTRUMENT_PACKAGES = {
    "recurse_file": "awrecurse",
    "predict_engines": "awpredict",
    "predict_conforms": "awpredict",
    "predict_rollout": "awpredict",
    "repl_run": "awrepl",
    "repl_reset": "awrepl",
    "routine_list": "awrise",
    "routine_status": "awrise",
    "neuron_swarm_fire": "awneuron",
    "microsec_triage": "awpatch",
    "world_engine_dream": "awengine",
    "verify_imagined_futures": "awmodel",
    "mcts_verify_futures": "awmodel",
}


def _package_importable(name: str) -> bool:
    import importlib.util

    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError) as exc:  # a broken finder or a spec-less stub
        logger.debug("find_spec(%s) failed: %s", name, exc)
        return name in sys.modules


def _init_instruments_tools():
    """Populate the instruments category with the tools whose package imports.

    Rebuilt on every registration (find_spec is a cheap path lookup, no import), so
    a package installed or removed while the daemon runs is reflected on the next
    agent build.
    """
    TOOL_CATEGORIES["instruments"] = [
        fn for fn in _INSTRUMENTS_TOOLS
        if _package_importable(_INSTRUMENT_PACKAGES.get(fn.__name__, fn.__name__))
    ]
    for fn in TOOL_CATEGORIES["instruments"]:
        TOOL_INTENT_CATEGORIES.setdefault(
            fn, ["code", "analysis", "research", "planning", "debug"]
        )


# ─────────────────────────────────────────────────────────────────────────
# Skills — search and load what this box already knows how to do
# ─────────────────────────────────────────────────────────────────────────
#
# Two formats share the same directories: SkillStore writes learned skills as
# <slug>.json under ~/.aither/skills, and packs / the skill library ship
# <name>/SKILL.md (or <name>.md) under the same dirs plus AITHER_SKILL_DIRS. Until
# these tools a turn could do neither: no skill tool existed in adk or in the gateway
# catalogue, so a skill the box had learned or installed was invisible to the model.

_SKILL_BODY_CAP = 3000  # Genesis's per-skill cap: enough for steps, not a whole manual
_SKILL_SCAN_CAP = 2000  # files per call; a runaway skill dir must not stall a turn


def _skill_index() -> list[dict]:
    """Every skill on disk as ``{name, description, path, kind, text}``; first wins."""
    from adk.pack_activation import _describe, _skill_search_dirs

    seen: set[str] = set()
    out: list[dict] = []

    def _add(entry: dict) -> None:
        key = entry["name"].strip().lower()
        if key and key not in seen:
            seen.add(key)
            out.append(entry)

    scanned = 0
    for d in _skill_search_dirs():
        if not d.is_dir() or scanned >= _SKILL_SCAN_CAP:
            continue
        for jp in sorted(d.glob("*.json"))[:_SKILL_SCAN_CAP - scanned]:
            scanned += 1
            try:
                data = json.loads(jp.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                logger.debug("skill file %s unreadable: %s", jp, exc)
                continue
            if not isinstance(data, dict) or not data.get("name"):
                continue
            steps = [str(x) for x in (data.get("steps") or [])]
            extra = [str(x) for x in (data.get("tools_used") or []) + (data.get("tags") or [])]
            desc = str(data.get("description") or "")
            _add({"name": str(data["name"]), "description": desc[:240], "path": str(jp),
                  "kind": "json", "text": " ".join([desc, *steps, *extra])})
        md = sorted(d.glob("*/SKILL.md")) + sorted(d.glob("*.md"))
        for mp in md[:max(0, _SKILL_SCAN_CAP - scanned)]:
            scanned += 1
            fallback = mp.parent.name if mp.name == "SKILL.md" else mp.stem
            name, desc = _describe(mp, fallback)
            _add({"name": name, "description": desc, "path": str(mp), "kind": "md",
                  "text": desc})
    return out


def _skill_tokens(text: str) -> list[str]:
    return [t for t in re.findall(r"[a-z0-9]+", (text or "").lower()) if len(t) > 2]


def _skill_search_sync(query: str, k: int) -> str:
    toks = _skill_tokens(query)
    if not toks:
        return json.dumps({"error": "query is empty"})
    scored: list[tuple[int, dict]] = []
    for e in _skill_index():
        name = e["name"].lower()
        blob = f"{name} {e['description']} {e['text']}".lower()
        score = sum(2 if t in name else 1 for t in toks if t in blob)
        if score:
            scored.append((score, e))
    scored.sort(key=lambda p: p[0], reverse=True)
    hits = [{"name": e["name"], "description": e["description"], "kind": e["kind"]}
            for _, e in scored[:k]]
    return json.dumps({"count": len(hits), "results": hits,
                       "next": "skill_load(name) returns a skill's full instructions"})


async def skill_search(query: str) -> str:
    """Search saved how-to skills for a task."""
    # One argument on purpose: this schema ships on every turn (core menu), and a
    # top-5 list is all a turn needs before skill_load.
    try:
        return await asyncio.to_thread(_skill_search_sync, query, 5)
    except Exception as e:  # noqa: BLE001 -- surfaced to the agent
        logger.warning("skill_search failed: %s", e)
        return json.dumps({"error": f"{type(e).__name__}: {e}"})


def _skill_slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")


def _skill_load_sync(name: str) -> str:
    want = (name or "").strip().lower()
    if not want:
        return json.dumps({"error": "name is empty"})
    index = _skill_index()
    entry = next((e for e in index if e["name"].lower() == want), None) or next(
        (e for e in index if _skill_slug(e["name"]) == _skill_slug(want)), None)
    if entry is None:
        return json.dumps({"error": f"no skill named {name!r}",
                           "hint": "skill_search(query) lists the skill names"})
    path = Path(entry["path"])
    if entry["kind"] == "json":
        data = json.loads(path.read_text(encoding="utf-8"))
        steps = "\n".join(f"{i}. {st}" for i, st in enumerate(data.get("steps") or [], 1))
        tools = ", ".join(map(str, data.get("tools_used") or []))
        body = f"# {entry['name']}\n{data.get('description', '')}\n\n{steps}"
        if tools:
            body += f"\n\nTools used: {tools}"
    else:
        body = path.read_text(encoding="utf-8", errors="replace")
    if len(body) > _SKILL_BODY_CAP:
        body = (body[:_SKILL_BODY_CAP]
                + f"\n[truncated: {len(body) - _SKILL_BODY_CAP} more chars in {path}]")
    return body


async def skill_load(name: str) -> str:
    """Load one skill's full instructions by name (from skill_search).

    name: the skill name
    """
    try:
        return await asyncio.to_thread(_skill_load_sync, name)
    except Exception as e:  # noqa: BLE001 -- surfaced to the agent
        logger.warning("skill_load(%s) failed: %s", name, e)
        return json.dumps({"error": f"{type(e).__name__}: {e}"})


_SKILL_TOOLS = [skill_search, skill_load]


# ─────────────────────────────────────────────────────────────────────────
# A2A — hand a message to a peer agent over the signed A2A protocol
# ─────────────────────────────────────────────────────────────────────────


def _a2a_sender_name() -> str:
    """The identity this process signs as: the served agent, never a model argument.

    A sender name taken from the call would let the model sign with any local
    agent's key, so it is read from the running server's state instead.
    """
    srv = sys.modules.get("adk.server")
    state = getattr(srv, "_state", None)
    if isinstance(state, dict) and state.get("identity"):
        return str(state["identity"])
    return "adk-client"


def _a2a_reply(agent_name: str, res: dict) -> str:
    texts: list[str] = []
    msg = res.get("message") or {}
    for part in (msg.get("parts") or []) if isinstance(msg, dict) else []:
        if isinstance(part, dict) and part.get("text"):
            texts.append(str(part["text"]))
    task = res.get("task") if isinstance(res.get("task"), dict) else {}
    status = task.get("status") if isinstance(task.get("status"), dict) else {}
    out = {
        "agent": agent_name,
        "reply": "\n".join(texts)[:4000],
        "task_id": task.get("id", ""),
        "state": status.get("state", ""),
    }
    # A failed peer task carries its reason only in status.message; without it the
    # model saw state=failed and an empty reply, and retried blind.
    if status.get("message") and status.get("state") != "completed":
        out["detail"] = str(status["message"])[:1000]
    return json.dumps(out)


async def a2a_send(agent_name: str, text: str, timeout: int = 120) -> str:
    """Send a message to another agent over A2A and return its reply.

    agent_name: the peer agent's name
    """
    sender = _a2a_sender_name()
    if (agent_name or "").strip().lower() == sender.strip().lower():
        # A turn that messages itself re-enters its own /a2a handler, which can call
        # a2a_send again: an unbounded chain the outer timeout does not cancel.
        return json.dumps({"error": f"a2a_send cannot message itself ({sender})"})
    try:
        from adk.a2a_client import send_message
    except Exception as e:  # noqa: BLE001 -- surfaced to the agent
        return json.dumps({"error": f"a2a client unavailable: {e}"})
    try:
        budget = max(5, min(int(timeout or 120), 600))
    except (TypeError, ValueError):
        budget = 120
    try:
        res = await send_message(agent_name, text, this_agent_name=sender,
                                 timeout=budget)
    except Exception as e:  # noqa: BLE001 -- surfaced to the agent
        logger.warning("a2a_send to %s failed: %s", agent_name, e)
        return json.dumps({"error": f"{type(e).__name__}: {e}"})
    # A trust refusal (AITHER_A2A_REQUIRE_TRUST on the peer) comes back verbatim: it
    # is the correct fail-closed answer and the model must see why, not a summary.
    if not isinstance(res, dict) or "error" in res:
        return json.dumps(res, default=str)[:4000]
    return _a2a_reply(agent_name, res)


_A2A_TOOLS = [a2a_send]


# ─────────────────────────────────────────────────────────────────────────
# Workspace Intelligence tools — people analytics, meetings, email, collab
# ─────────────────────────────────────────────────────────────────────────

def _wi_base_url() -> str:
    """Resolve workspace intelligence base URL."""
    return os.getenv(
        "ADK_APP_PROXY_URL",
        os.getenv("AITHER_GENESIS_URL", "http://localhost:8001"),
    ).rstrip("/")


def _wi_get(path: str, params: dict | None = None) -> str:
    """GET workspace intelligence endpoint with graceful degradation."""
    import httpx
    url = f"{_wi_base_url()}{path}"
    try:
        resp = httpx.get(url, params=params, timeout=10)
        if resp.status_code == 200:
            return json.dumps(resp.json(), indent=2)
        return json.dumps({"error": f"HTTP {resp.status_code}", "detail": resp.text[:300]})
    except Exception as e:
        return json.dumps({"error": str(e)})


def workspace_health(days: int = 7) -> str:
    """Get workspace health score and engagement metrics.

    Returns composite health score (0-100), active users, engagement rate,
    meeting/email/message volume, activity trends, and top contributors.

    Args:
        days: Number of days to analyze (default 7)
    """
    return _wi_get("/api/workspace-intelligence/health", {"days": days})


def email_intelligence(days: int = 30) -> str:
    """Analyze email patterns: top senders, categories, busiest hours.

    Provides sender frequency, VIP/urgent/approval/FYI categorization,
    peak activity hours, and thread depth analysis.

    Args:
        days: Number of days to analyze (default 30)
    """
    return _wi_get("/api/workspace-intelligence/email-intelligence", {"days": days})


def meeting_intelligence(days: int = 30) -> str:
    """Analyze meeting patterns: time spent, types, top collaborators, free time.

    Shows total hours in meetings, type breakdown (1:1, team, all-hands),
    top meeting partners, busiest days, and free time percentage.

    Args:
        days: Number of days to analyze (default 30)
    """
    return _wi_get("/api/workspace-intelligence/meeting-intelligence", {"days": days})


def collaboration_signals(days: int = 30) -> str:
    """Get team collaboration metrics: interaction density, pairs, silos.

    Analyzes cross-channel collaboration from meetings, emails, messages.
    Identifies strongest pairs, communication flow, and potential silos.

    Args:
        days: Number of days to analyze (default 30)
    """
    return _wi_get("/api/workspace-intelligence/collaboration", {"days": days})


def person_intelligence(person_id: str, days: int = 30) -> str:
    """Get engagement and activity profile for a specific person.

    Returns engagement score, email volume, meetings, activity trends,
    and top contacts for the specified person.

    Args:
        person_id: Person identifier (email or user ID)
        days: Number of days to analyze (default 30)
    """
    return _wi_get(f"/api/workspace-intelligence/person/{person_id}", {"days": days})


def relationship_insights() -> str:
    """Get network relationship analytics from the social graph.

    Returns relationship type distribution, network density,
    key connectors, and isolated members needing support.
    """
    return _wi_get("/api/workspace-intelligence/relationships")


def post_to_social(text: str, platforms: str = "bluesky,linkedin") -> str:
    """Create a social media post across selected platforms.

    Args:
        text: Post content
        platforms: Comma-separated platform names (default: bluesky,linkedin)
    """
    import httpx
    url = f"{_wi_base_url()}/api/social/posts/draft"
    plat_list = [p.strip() for p in platforms.split(",") if p.strip()]
    try:
        resp = httpx.post(url, json={"text": text, "platforms": plat_list}, timeout=10)
        if resp.status_code == 200:
            data = resp.json()
            post_id = data.get("id", "")
            if post_id:
                httpx.post(f"{_wi_base_url()}/api/social/posts/{post_id}/publish", timeout=10)
            return json.dumps(data, indent=2)
        return json.dumps({"error": f"HTTP {resp.status_code}"})
    except Exception as e:
        return json.dumps({"error": str(e)})


def social_analytics(days: int = 30) -> str:
    """Get social media engagement metrics and top posts.

    Args:
        days: Number of days to analyze (default 30)
    """
    return _wi_get("/api/social/analytics", {"days": days})


def executive_briefing() -> str:
    """Get unified morning briefing: calendar, priority emails, tasks, messages.

    Returns today's events, next meeting countdown, priority items
    (VIP emails, urgent tasks, imminent meetings), and unread counts.
    """
    return _wi_get("/api/executive/briefing")


def meeting_prep(event_id: str, title: str = "") -> str:
    """Prepare for a meeting: talking points, related docs, attendee context.

    Args:
        event_id: Calendar event ID to prepare for
        title: Meeting title for additional context
    """
    import httpx
    url = f"{_wi_base_url()}/api/executive/meeting/prep"
    try:
        resp = httpx.post(url, json={"event_id": event_id, "title": title}, timeout=15)
        if resp.status_code == 200:
            return json.dumps(resp.json(), indent=2)
        return json.dumps({"error": f"HTTP {resp.status_code}"})
    except Exception as e:
        return json.dumps({"error": str(e)})


def email_triage(email_id: str, subject: str, sender: str, body: str) -> str:
    """Categorize an email by importance: VIP, urgent, approval, or FYI.

    Args:
        email_id: Email identifier
        subject: Email subject line
        sender: Sender email address
        body: Email body text
    """
    import httpx
    url = f"{_wi_base_url()}/api/executive/email/triage"
    try:
        resp = httpx.post(url, json={
            "email_id": email_id, "subject": subject,
            "sender": sender, "body": body,
        }, timeout=10)
        if resp.status_code == 200:
            return json.dumps(resp.json(), indent=2)
        return json.dumps({"error": f"HTTP {resp.status_code}"})
    except Exception as e:
        return json.dumps({"error": str(e)})


def rag_search(query: str, top_k: int = 5) -> str:
    """Search document knowledge base for relevant content.

    Args:
        query: Search query
        top_k: Number of results (default 5)
    """
    import httpx
    url = f"{_wi_base_url()}/api/documents/search"
    try:
        resp = httpx.post(url, json={"query": query, "top_k": top_k}, timeout=10)
        return resp.text if resp.status_code == 200 else json.dumps({"error": f"HTTP {resp.status_code}"})
    except Exception as e:
        return json.dumps({"error": str(e)})


def staff_search(query: str) -> str:
    """Search staff/team members by skills, role, department, or name.

    Args:
        query: Search criteria (name, skill, role, etc.)
    """
    import httpx
    url = f"{_wi_base_url()}/api/people/search"
    try:
        resp = httpx.post(url, json={"query": query}, timeout=10)
        return resp.text if resp.status_code == 200 else json.dumps({"error": f"HTTP {resp.status_code}"})
    except Exception as e:
        return json.dumps({"error": str(e)})


def generate_document(document_type: str, instructions: str = "", context: str = "") -> str:
    """Generate a formatted document (report, summary, proposal, etc.).

    Args:
        document_type: Type of document (report, summary, proposal, resume, etc.)
        instructions: Additional generation instructions
        context: Background context for the document
    """
    import httpx
    url = f"{_wi_base_url()}/api/content/generate"
    try:
        resp = httpx.post(url, json={
            "document_type": document_type,
            "instructions": instructions, "context": context,
        }, timeout=30)
        return resp.text if resp.status_code == 200 else json.dumps({"error": f"HTTP {resp.status_code}"})
    except Exception as e:
        return json.dumps({"error": str(e)})


# Domain tags for workspace tools — matches capability_domains.yaml
_WORKSPACE_TOOL_DOMAINS: dict[str, str] = {
    "workspace_health": "workspace_intelligence",
    "email_intelligence": "workspace_intelligence",
    "meeting_intelligence": "workspace_intelligence",
    "collaboration_signals": "workspace_intelligence",
    "person_intelligence": "workspace_intelligence",
    "relationship_insights": "workspace_intelligence",
    "post_to_social": "social_marketing",
    "social_analytics": "social_marketing",
    "executive_briefing": "executive_assistant",
    "meeting_prep": "executive_assistant",
    "email_triage": "executive_assistant",
    "rag_search": "documents",
    "staff_search": "people",
    "generate_document": "documents",
}

_WORKSPACE_TOOLS = [
    # Intelligence
    workspace_health, email_intelligence, meeting_intelligence,
    collaboration_signals, person_intelligence, relationship_insights,
    # Social / Marketing
    post_to_social, social_analytics,
    # Executive Assistant
    executive_briefing, meeting_prep, email_triage,
    # Documents / Knowledge
    rag_search, staff_search, generate_document,
]


def _init_workspace_tools():
    """Lazily populate the workspace category.

    Respects AITHER_ENABLED_DOMAINS env var (comma-separated).
    If unset, all workspace tools are registered.
    """
    if TOOL_CATEGORIES.get("workspace"):
        return
    enabled_raw = os.getenv("AITHER_ENABLED_DOMAINS", "")
    if enabled_raw:
        enabled = {d.strip() for d in enabled_raw.split(",") if d.strip()}
        TOOL_CATEGORIES["workspace"] = [
            fn for fn in _WORKSPACE_TOOLS
            if _WORKSPACE_TOOL_DOMAINS.get(fn.__name__, "") in enabled
        ]
    else:
        TOOL_CATEGORIES["workspace"] = _WORKSPACE_TOOLS


# ─────────────────────────────────────────────────────────────────────────
# Safety & Escalation tools
# ─────────────────────────────────────────────────────────────────────────

async def escalate_to_human(
    reason: str,
    action: str = "",
    urgency: str = "medium",
) -> str:
    """Request human review for uncertain or risky actions.

    Use when you're about to perform an irreversible action, when
    confidence is low, or when the task involves sensitive systems.

    Args:
        reason: Why escalation is needed
        action: The action requiring approval (e.g. deploy.production)
        urgency: low, medium, high, or critical
    """
    # Try AitherOS escalation endpoint first
    try:
        from adk.aither_bridge import get_bridge
        bridge = get_bridge()
        if bridge and bridge.connected:
            result = await bridge.post(
                "/escalations/create",
                {"reason": reason, "action_type": action, "urgency": urgency},
            )
            return json.dumps(result)
    except Exception:
        pass

    # Standalone: raise a DECISION CARD. This used to be a log line plus
    # "status": "logged_locally", which is the silent-no-op pattern living in
    # the one tool whose entire purpose is to reach a person — the agent
    # reported an escalation, the owner was told nothing, and the run either
    # stalled or guessed. A card is durable, raises a window the owner can
    # click, and delivers the answer back to this session.
    logger.warning("[ESCALATION] %s | action=%s urgency=%s", reason, action, urgency)
    try:
        from adk.decisions.agent_tools import raise_card

        card = raise_card(
            (action or "Approval needed")[:120],
            summary=reason,
            kind="blocked",
            # This tool's vocabulary is low/medium/high/critical; the card's is
            # low/normal/high/critical. Mapping it wrong would silently downgrade
            # every "medium" escalation to the quietest tier.
            urgency={"medium": "normal"}.get(urgency, urgency if urgency in
                                             ("low", "normal", "high", "critical")
                                             else "high"),
            options=[
                {"key": "approve", "label": "Approve — go ahead",
                 "consequence": f"I perform: {action or reason}"},
                {"key": "deny", "label": "Deny — do not do it",
                 "consequence": "I stop and report what I was about to do."},
            ],
            recommend="deny",
            default="deny",  # fail-closed: no answer must never mean approval
        )
    except Exception as exc:  # noqa: BLE001 - escalation must not kill the turn
        return json.dumps({
            "status": "escalation_failed",
            "error": str(exc),
            "reason": reason,
            "action": action,
            "guidance": (
                "The escalation could NOT be raised to the owner. Do not treat "
                "this as approval — stop and report that you could not ask."
            ),
        })
    return json.dumps({
        "status": "awaiting_human",
        "card_id": card.id,
        "reason": reason,
        "action": action,
        "urgency": card.urgency,
        "default_if_unanswered": card.default_key,
        "guidance": (
            f"Raised decision card {card.id} to the owner. Poll it with "
            f"check_human('{card.id}'), or call ask_human(..., wait_seconds=N) "
            f"next time if you need to block. If nobody answers, the declared "
            f"default is '{card.default_key}' — which is DENY."
        ),
    })


async def check_safety_gate(
    tool_name: str,
    args: str = "{}",
) -> str:
    """Check if a tool call is allowed by safety gates.

    Call this before performing risky operations to verify
    the action is within your permission level.

    Args:
        tool_name: Name of the tool to check
        args: JSON string of tool arguments
    """
    from adk.safety import ActionGate
    gate = ActionGate()
    action_type = gate.classify_tool(tool_name)
    try:
        parsed_args = json.loads(args) if args else {}
    except json.JSONDecodeError:
        parsed_args = {}
    result = gate.check(action_type, parsed_args)
    return json.dumps({
        "decision": result.decision.value,
        "reason": result.reason,
        "action_type": action_type,
    })


# ─────────────────────────────────────────────────────────────────────────────
# Structured-data ML (TabFM tabular + TimesFM time-series) — zero-shot inference.
# These are NON-LLM foundation models served by a structured-ML inference service
# (default :8192). The tools POST directly to that service, resolved from the
# AITHER_STRUCTURED_ML_URL env var (set this to your deployment's service URL).
# The agent-side gate is pack-domain enablement — only identities with the
# "structured_ml" category get these tools. "Training" here is in-context: hand
# over a labeled support set, get predictions in one forward pass — no gradient step.
# ─────────────────────────────────────────────────────────────────────────────


_STRUCTURED_ML_DEFAULT_URL = "http://localhost:8192"


def _structured_ml_url() -> str:
    """Resolve the structured-ML service base URL from env, http/https only.

    Defense-in-depth: reject any URL whose scheme isn't http/https so a mis-set
    value can't redirect the tool to a file://, gopher:// (etc.) target. A
    private/loopback host is allowed here (unlike web_fetch) — the inference
    service is a trusted deployment endpoint set via AITHER_STRUCTURED_ML_URL.
    """
    url = os.getenv("AITHER_STRUCTURED_ML_URL", _STRUCTURED_ML_DEFAULT_URL).strip()
    if not url.lower().startswith(("http://", "https://")):
        return _STRUCTURED_ML_DEFAULT_URL
    return url


# Cap the JSON we hand back to the model — a big query batch can return a large
# predictions/probabilities matrix that would bloat the agent's context. Beyond
# this, we return a compact summary (counts + a small sample) instead of the raw
# blob, and tell the agent how to narrow the request.
_STRUCTURED_ML_MAX_RESP_CHARS = 20_000


def _structured_ml_post(path: str, payload: dict, timeout: float = 90.0) -> str:
    import httpx

    url = f"{_structured_ml_url()}{path}"
    try:
        _tls = os.getenv("AITHER_TLS_VERIFY", "true").lower() != "false"
        with httpx.Client(timeout=timeout, verify=_tls) as c:
            resp = c.post(url, json=payload)
            if resp.status_code >= 400:
                try:
                    detail = resp.json().get("detail", resp.text)
                except Exception:  # noqa: BLE001 - fall back to raw body
                    detail = resp.text
                return json.dumps({"error": f"HTTP {resp.status_code}: {detail}"})
            return _cap_response(resp.json())
    except Exception as e:  # noqa: BLE001 - surface transport errors to the agent
        return json.dumps({"error": str(e)})


def _cap_response(data: dict) -> str:
    """Serialise a service response, summarising it if it would bloat context."""
    full = json.dumps(data)
    if len(full) <= _STRUCTURED_ML_MAX_RESP_CHARS:
        return full
    preds = data.get("predictions") if isinstance(data, dict) else None
    summary: dict = {
        "truncated": True,
        "note": (
            "Response too large to return in full; showing a summary. Re-run on a "
            "smaller batch of query_rows/series to get complete per-row output."
        ),
    }
    if isinstance(preds, list):
        summary["n_predictions"] = len(preds)
        summary["predictions_sample"] = preds[:50]
    else:
        summary["keys"] = list(data.keys()) if isinstance(data, dict) else None
    return json.dumps(summary)


def tabular_classify(
    support_rows: list[dict[str, Any]], target: str, query_rows: list[dict[str, Any]]
) -> str:
    """Classify tabular rows with TabFM (zero-shot in-context; up to 10 classes).

    Hand over a few labeled examples as the support set and get predicted classes +
    probabilities for the query rows — no training step. Use this to adapt to a new
    labeled dataset on the fly instead of getting stuck.

    Args:
        support_rows: Labeled examples; each is a dict of features INCLUDING the target column.
        target: Name of the label column present in support_rows.
        query_rows: Rows (dicts of features) to classify.
    """
    return _structured_ml_post(
        "/tabular/classify",
        {"support_rows": support_rows, "target": target, "query_rows": query_rows},
    )


def tabular_regress(
    support_rows: list[dict[str, Any]], target: str, query_rows: list[dict[str, Any]]
) -> str:
    """Predict a numeric target for tabular rows with TabFM (zero-shot in-context).

    Args:
        support_rows: Labeled examples; each is a dict of features INCLUDING the numeric target column.
        target: Name of the numeric target column present in support_rows.
        query_rows: Rows (dicts of features) to predict.
    """
    return _structured_ml_post(
        "/tabular/regress",
        {"support_rows": support_rows, "target": target, "query_rows": query_rows},
    )


def timeseries_forecast(series: list[float], horizon: int) -> str:
    """Forecast future values of a time series with TimesFM (zero-shot).

    Args:
        series: History as a list of numbers. (Several series at once — a list of
            lists — is also accepted by the service for batch forecasting.)
        horizon: Number of future steps to forecast.
    """
    return _structured_ml_post(
        "/timeseries/forecast", {"series": series, "horizon": horizon}
    )


def tabular_teach(
    task: str, labeled_rows: list[dict[str, Any]], target: str, mode: str = "classify"
) -> str:
    """Teach a tabular task new labeled examples so it adapts to new data.

    Accumulates a per-task support set (kept under YOUR tenant) and only keeps the
    new rows if held-out accuracy doesn't regress (accept-or-rollback). This is how
    an agent gets better at a classification/regression task over time WITHOUT any
    training run — next `tabular_classify` on the same task can reuse what was taught.

    Args:
        task: A stable task name (e.g. "lead-scoring"); namespaced under your tenant.
        labeled_rows: New labeled examples; each a dict of features INCLUDING the target column.
        target: Name of the target column present in labeled_rows.
        mode: "classify" (default) or "regress".
    """
    import httpx

    url = f"{_genesis_url()}/ml/teach"
    payload = {"task": task, "labeled_rows": labeled_rows, "target": target, "mode": mode}
    try:
        _tls = os.getenv("AITHER_TLS_VERIFY", "true").lower() != "false"
        with httpx.Client(timeout=90.0, verify=_tls) as c:
            resp = c.post(url, json=payload)
            if resp.status_code >= 400:
                try:
                    detail = resp.json().get("detail", resp.text)
                except Exception:  # noqa: BLE001
                    detail = resp.text
                return json.dumps({"error": f"HTTP {resp.status_code}: {detail}"})
            return _cap_response(resp.json())
    except Exception as e:  # noqa: BLE001 - surface transport errors to the agent
        return json.dumps({"error": str(e)})


def _genesis_url() -> str:
    url = os.getenv("AITHER_GENESIS_URL", "http://localhost:8001").strip()
    if not url.lower().startswith(("http://", "https://")):
        return "http://localhost:8001"
    return url


# ─────────────────────────────────────────────────────────────────────────────
# Strata — the tiered virtual filesystem / artifact registry (HOT / WARM / COLD
# tiers, aither:// URIs). `adk.strata` already ships the client and
# `agent.strata` exposes it; these are the agent-facing verbs.
#
# THE TENANT IS NEVER A TOOL ARGUMENT. It is bound at registration from the
# agent's own identity (identity raw -> AITHER_TENANT_SLUG -> the client's
# default tenant) and baked into every key these tools touch. A model that names
# another tenant — in a `tenant:` / `aither://` prefix or as a `tenant=` keyword —
# is REFUSED with the bound tenant named, so it can retry inside its namespace
# instead of silently reading someone else's.
#
# The category is off unless the agent lists `strata` or the process sets
# AITHER_STRATA_TOOLS=1 (same opt-in shape as AITHER_BACKGROUND_TOOLS). Writes
# are a second, separate opt-in (AITHER_STRATA_WRITE=1) and, when registered,
# carry action_class="write" so an AuthContext-gated principal must hold the
# write action class — the framework's declared write gate. Calling the write
# function directly is refused too: the flag is read at CALL time, so a
# registration that predates the env cannot arm it.
# ─────────────────────────────────────────────────────────────────────────────

STRATA_TOOLS_ENV = "AITHER_STRATA_TOOLS"
STRATA_WRITE_ENV = "AITHER_STRATA_WRITE"
STRATA_READ_CAP = 4000  # chars inlined per read; the rest is a range read
STRATA_READ_CAP_MAX = 200_000
STRATA_LIST_MAX = 1000
_STRATA_DEFAULT_TENANT = "default"
_STRATA_TENANT_ARG_NAMES = ("tenant", "tenant_slug", "workspace", "workspace_id")


def _strata_truthy(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes", "on")


def strata_tools_enabled() -> bool:
    """True when the process opted into the strata category (AITHER_STRATA_TOOLS)."""
    return _strata_truthy(STRATA_TOOLS_ENV)


def strata_writes_enabled() -> bool:
    """True when the process opted into Strata WRITES (AITHER_STRATA_WRITE)."""
    return _strata_truthy(STRATA_WRITE_ENV)


def _strata_client() -> Any:
    from adk.strata import get_strata

    return get_strata()


def strata_tenant_for(agent: Any = None) -> str:
    """The Strata tenant this agent works as, from its CONFIGURED identity.

    Order: the identity's own `tenant`/`tenant_slug` -> AITHER_TENANT_SLUG (the
    workspace this process was configured for) -> the Strata client's default.
    There is deliberately no argument here: nothing a model emits can reach it.
    """
    raw = getattr(getattr(agent, "_identity", None), "raw", None)
    if isinstance(raw, dict):
        for key in ("tenant", "tenant_slug"):
            value = raw.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    env = (os.environ.get("AITHER_TENANT_SLUG") or "").strip()
    if env:
        return env
    try:
        return str(_strata_client().default_tenant or _STRATA_DEFAULT_TENANT)
    except Exception:  # noqa: BLE001 -- a missing client must not block registration
        return _STRATA_DEFAULT_TENANT


def _strata_key(raw_path: str, tenant: str) -> tuple[str, str]:
    """(key, refusal) for a caller path, in *tenant*'s namespace.

    Accepts `tenant:<t>/<key>` and `aither://<t>/<key>` prefixes so a pasted
    service URI still works, but a prefix naming a DIFFERENT tenant is refused:
    the tenant is the agent's identity, and a quiet re-scope would be worse than
    an error (the model would believe it read one thing and get another).
    """
    raw = (raw_path or "").strip().replace("\\", "/")
    claim = ""
    if raw.startswith("aither://"):
        claim, _, raw = raw[len("aither://"):].partition("/")
    elif raw.startswith("tenant:"):
        claim, _, raw = raw[len("tenant:"):].partition("/")
    key = raw.lstrip("/")
    claim = claim.strip()
    if claim and claim != tenant:
        return "", (
            f"{raw_path!r} names tenant {claim!r}; this agent works as {tenant!r}. "
            "The tenant is bound to the agent's identity and is never a tool argument."
        )
    if not key.strip("/"):
        return "", f"{raw_path!r} has no key; pass e.g. 'codegraph/index.json'."
    if any(part in ("..", ".") for part in key.split("/")):
        return "", f"{raw_path!r} is not a normalised Strata key."
    return key, ""


def _strata_tenant_arg_refusal(extra: dict, tenant: str) -> str:
    """A tenant-shaped keyword the model invented is refused, never quietly applied."""
    if not isinstance(extra, dict):
        return ""
    for name in _STRATA_TENANT_ARG_NAMES:
        if name in extra:
            return json.dumps({
                "error": (f"{name}= is not accepted: this agent's Strata tenant is "
                          f"{tenant!r}, bound at registration."),
                "tenant": tenant,
            })
    return ""


def make_strata_tools(tenant: str, client_getter: Any = None) -> list:
    """Build the tenant-bound `strata_*` tools (a fresh closure set per agent).

    client_getter: callable returning the Strata client. Defaults to the
    process-wide `get_strata()`; registration passes the AGENT's own client so an
    injected backend (tests, a sovereign instance) is the one actually used.
    """
    get_client = client_getter or _strata_client

    async def strata_list(prefix: str = "", limit: int = 200, **_ignored) -> str:
        """List keys in this agent's Strata namespace (the artifact registry).

        prefix: key prefix to filter by, e.g. "codegraph/" (empty = everything)
        limit: maximum keys to return (default 200, capped at 1000)
        """
        refusal = _strata_tenant_arg_refusal(_ignored, tenant)
        if refusal:
            return refusal
        key = ""
        if (prefix or "").strip():
            key, refusal = _strata_key(prefix, tenant)
            if refusal:
                return json.dumps({"error": refusal, "tenant": tenant})
        try:
            count = int(limit or 200)
        except (TypeError, ValueError):
            count = 200
        count = max(1, min(count, STRATA_LIST_MAX))
        try:
            keys = await get_client().list(prefix=key, tenant=tenant)
        except Exception as exc:  # noqa: BLE001 -- report, never raise out of a tool
            return json.dumps({"error": str(exc), "tenant": tenant})
        keys = [str(k) for k in (keys or [])]
        return json.dumps({"tenant": tenant, "prefix": key, "count": len(keys),
                           "keys": keys[:count], "truncated": len(keys) > count})

    async def strata_read(path: str, offset: int = 0, max_chars: int = 0,
                          **_ignored) -> str:
        """Read one Strata object as text (large values are clipped, not dropped).

        path: key, e.g. "artifacts/run-42/summary.md"
        offset: character to start at (0 = the beginning)
        max_chars: characters to return (0 = 4000; capped at 200000)
        """
        refusal = _strata_tenant_arg_refusal(_ignored, tenant)
        if refusal:
            return refusal
        key, refusal = _strata_key(path, tenant)
        if refusal:
            return json.dumps({"error": refusal, "tenant": tenant})
        try:
            offset = max(0, int(offset or 0))
        except (TypeError, ValueError):
            offset = 0
        try:
            cap = int(max_chars or STRATA_READ_CAP)
        except (TypeError, ValueError):
            cap = STRATA_READ_CAP
        cap = max(1, min(cap, STRATA_READ_CAP_MAX))
        try:
            data = await get_client().read(f"tenant:{tenant}/{key}")
        except Exception as exc:  # noqa: BLE001 -- report, never raise out of a tool
            return json.dumps({"error": str(exc), "tenant": tenant, "path": key})
        if data is None:
            return json.dumps({
                "error": f"no such key: {key}",
                "tenant": tenant,
                "hint": "strata_list shows what this agent has stored.",
            })
        if isinstance(data, str):
            data = data.encode("utf-8")
        try:
            text = bytes(data).decode("utf-8")
        except (UnicodeDecodeError, TypeError):
            size = len(data) if hasattr(data, "__len__") else 0
            return json.dumps({"error": "binary object; strata_read returns text only",
                               "tenant": tenant, "path": key, "bytes": size})
        piece = text[offset:offset + cap]
        out = {
            "tenant": tenant,
            "path": key,
            "chars": len(text),
            "offset": offset,
            "content": piece,
            "truncated": offset + len(piece) < len(text),
        }
        if out["truncated"]:
            out["next_offset"] = offset + len(piece)
            out["hint"] = (
                f"Inline & Spill: {len(piece)} chars inlined. Call strata_read with "
                f"offset={offset + len(piece)} to continue (max_chars up to "
                f"{STRATA_READ_CAP_MAX})."
            )
        return json.dumps(out)

    async def strata_write(path: str, content: str, **_ignored) -> str:
        """Store text in this agent's Strata namespace (opt-in; refuses when off).

        path: key, e.g. "artifacts/run-42/summary.md"
        content: text to store (serialize structured data with json.dumps yourself)
        """
        if not strata_writes_enabled():
            return json.dumps({
                "error": "strata_write is disabled",
                "tenant": tenant,
                "fix": f"set {STRATA_WRITE_ENV}=1 to enable Strata writes",
            })
        refusal = _strata_tenant_arg_refusal(_ignored, tenant)
        if refusal:
            return refusal
        key, refusal = _strata_key(path, tenant)
        if refusal:
            return json.dumps({"error": refusal, "tenant": tenant})
        if not isinstance(content, str):
            content = json.dumps(content, default=str)
        try:
            ok = await get_client().write(f"tenant:{tenant}/{key}", content)
        except Exception as exc:  # noqa: BLE001 -- report, never raise out of a tool
            return json.dumps({"error": str(exc), "tenant": tenant, "path": key})
        if not ok:
            return json.dumps({
                "error": f"write failed: {key}",
                "tenant": tenant,
                "hint": "No Strata backend accepted it; check AITHER_STRATA_URL.",
            })
        return json.dumps({"ok": True, "tenant": tenant, "path": key,
                           "bytes": len(content.encode("utf-8"))})

    return [strata_list, strata_read, strata_write]


def _register_strata_tools(agent: Any) -> int:
    """Register the tenant-bound strata tools on *agent*; write only when opted in."""
    tenant = strata_tenant_for(agent)

    def get_client():
        try:
            return agent.strata
        except Exception:  # noqa: BLE001 -- fall back to the process-wide client
            return _strata_client()

    tools = make_strata_tools(tenant, get_client)
    if not strata_writes_enabled():
        tools = [fn for fn in tools if fn.__name__ != "strata_write"]
    count = 0
    for fn in tools:
        action_class = "write" if fn.__name__ == "strata_write" else "read"
        agent._tools.register(fn, action_class=action_class, intent_categories=[])
        count += 1
    logger.info("Registered %d Strata tools for tenant %s on agent %s",
                count, tenant, getattr(agent, "name", "?"))
    return count


# ─────────────────────────────────────────────────────────────────────────────
# Registration
# ─────────────────────────────────────────────────────────────────────────────

# Stronger models as tools of the orchestrator (adk/model_tools.py): reasoning + vision.
from adk.model_tools import ask_reasoner, look_at  # noqa: E402 -- after the tool defs it joins

# Intent-aware tool categorization (for filtering by intent type)
# Maps tool functions to the intent types they're available for.
# Empty list = available for all intents (fail-open).
TOOL_INTENT_CATEGORIES = {
    # File I/O tools → code, file, analysis intents
    file_read: ["code", "file", "analysis"],
    file_write: ["code", "file"],
    file_edit: ["code", "file"],
    file_list: ["code", "file"],
    file_search: ["code", "file", "analysis"],
    # Shell execution → code, command intents
    shell_exec: ["code", "command"],
    # Disk space: a direct answer, so a model never has to guess shell properties for it
    disk_usage: ["command", "question", "analysis"],
    # The bigger models, as tools: hard reasoning / exact syntax, and eyes on an image
    ask_reasoner: ["code", "command", "analysis", "question", "research"],
    look_at: ["analysis", "question", "creative"],
    # Python execution → code, analysis intents
    python_exec: ["code", "analysis"],
    # Web tools → research, web_research, question intents
    web_search: ["research", "web_research", "question"],
    web_fetch: ["research", "web_research"],
    # Secrets management → all intents (security-relevant)
    secret_get: [],
    secret_set: [],
    secret_list: [],
    # Creative tools → all intents
    image_generate: [],
    image_refine: [],
    image_smart: [],
    # Git tools → code, analysis intents
    git_status: ["code", "analysis"],
    git_diff: ["code", "analysis"],
    git_log: ["code", "analysis"],
    git_add: ["code"],
    git_commit: ["code"],
    git_branch_list: ["code", "analysis"],
    # Code analysis → code, analysis intents
    code_search: ["code", "analysis"],
    code_symbols: ["code", "analysis"],
    repowise_search: ["code", "analysis"],
    swarm_code: ["code", "analysis"],
    fusion_build: ["code", "analysis"],
    fusion_escalate: [],
    openaw_business_pipeline: ["code", "analysis"],
    # ML tools → analysis, research intents
    tabular_classify: ["analysis", "research"],
    tabular_regress: ["analysis", "research"],
    timeseries_forecast: ["analysis", "research"],
    tabular_teach: ["analysis", "research"],
    # Safety tools → all intents
    escalate_to_human: [],
    check_safety_gate: [],
}

# Agent Notebook tools are registered lazily (they proxy the Genesis /notebooks/*
# router) — their intent categories are attached in _init_notebook_tools().

# Every Windows desktop tool with its action class (adk/desktop/tools.py).
from adk.desktop.tools import DESKTOP_TOOLS  # noqa: E402

# Vectorless tree search over long Markdown documents (PageIndex-style; adk/graph_rag).
from adk.graph_rag.page_index import doc_tree_search  # noqa: E402
from adk.quarantine import quarantine_fetch  # noqa: E402 -- joins the web category

# Tool category definitions
TOOL_CATEGORIES: dict = {
    "file_io": [file_read, file_write, file_edit, file_list, file_search],
    "shell": [shell_exec, disk_usage],
    "models": [ask_reasoner, look_at],
    "python": [python_exec],
    "web": [web_search, web_fetch, quarantine_fetch],
    "documents": [doc_tree_search],
    "secrets": [secret_get, secret_set, secret_list],
    "creative": [image_generate, image_refine, image_smart],
    "git": [git_status, git_diff, git_log, git_add, git_commit, git_branch_list],
    "code": [code_search, code_symbols],
    "repowise": [repowise_search],
    "swarm": [swarm_code],
    "fusion": [fusion_build, fusion_escalate, openaw_business_pipeline],
    "structured_ml": [tabular_classify, tabular_regress, timeseries_forecast, tabular_teach],
    "graph": [],  # populated lazily by _init_graph_tools()
    "safety": [escalate_to_human, fusion_escalate, check_safety_gate],
    "workspace": [],  # populated lazily by _init_workspace_tools()
    # "self" is registered via register_self_tools(agent) (closures over agent state),
    # not a flat function list — see register_builtin_tools below.
    "self": [],
    "voice": [],  # populated lazily by _init_voice_tools()
    "formbridge": [],  # populated lazily by _init_formbridge_tools()
    "notebooks": [],  # populated lazily by _init_notebook_tools()
    "persona": [],  # populated lazily by _init_persona_tools()
    "decisions": [],  # populated lazily by _init_decision_tools()
    "relay": [],  # populated lazily by _init_relay_tools()
    "queue": [],  # populated lazily by _init_queue_tools()
    "nest": [],  # populated lazily by _init_nest_tools()
    "browse": [],  # populated lazily by _init_browse_tools()
    "find": [],  # populated lazily by _init_find_tools()
    "instruments": [],  # populated lazily by _init_instruments_tools()
    # Registered by register_desktop_tools(agent) (the write-class ones keep their
    # action_class); listed here so category counts and env selection see them.
    "desktop": [fn for fn, _cls in DESKTOP_TOOLS],
    # Per-agent tenant-bound closures, registered by _register_strata_tools(agent) —
    # never a flat list, so the tenant cannot come from anywhere but the agent.
    "strata": [],
    "skills": _SKILL_TOOLS,
    "a2a": _A2A_TOOLS,
}

# Default categories for common identity profiles
# Every identity gets "self" by default — self-introspection is universally safe and
# directly addresses Reddit pain ("I asked the agent what it did and it lied").
#: Named toolpacks: a small, task-shaped subset a process can ask for by one word in
#: ADK_BUILTIN_TOOL_CATEGORIES (mixed with plain category names). "coding" is the set
#: the SWE-bench harness measured as sufficient for a fix (file, shell, python, git,
#: code navigation) plus the decision channel every agent keeps.
TOOLPACK_ALIASES: dict[str, list[str]] = {
    "coding": ["file_io", "shell", "python", "git", "code", "graph", "instruments", "decisions"],
    "minimal": ["file_io", "decisions"],
    "research": ["file_io", "web", "browse", "find", "graph", "instruments", "decisions"],
    "reasoning": ["file_io", "git", "code", "graph", "instruments", "models", "self", "decisions"],
    "awbricks": [
        "file_io", "git", "code", "graph", "instruments", "models",
        "browse", "find", "self", "decisions",
    ],
}


def categories_from_env(value: str) -> list[str] | None:
    """Parse ADK_BUILTIN_TOOL_CATEGORIES: a comma list of category names and/or toolpack
    aliases. Empty/unset -> None (identity default). Unknown names are dropped with a
    warning; an entry that resolves to NOTHING is also None, so a typo can never leave an
    agent with zero tools silently."""
    names = [n.strip() for n in (value or "").split(",") if n.strip()]
    if not names:
        return None
    out: list[str] = []
    for name in names:
        if name in TOOLPACK_ALIASES:
            out.extend(c for c in TOOLPACK_ALIASES[name] if c not in out)
        elif name in TOOL_CATEGORIES or name in ("self", "storage", "packs"):
            if name not in out:
                out.append(name)
        else:
            logger.warning("ADK_BUILTIN_TOOL_CATEGORIES: unknown category/toolpack %r ignored",
                           name)
    return out or None


IDENTITY_DEFAULTS = {
    "adk-daemon": [
        "file_io", "shell", "python", "web", "git", "code", "repowise", "swarm", "fusion", "graph",
        "workspace", "notebooks", "models", "safety", "self", "decisions", "instruments",
        "desktop",
        # browse/find were initialised and installed but in no identity's list, so the
        # awsh agent never had them; skills/a2a are the skill library and peer reach.
        "browse", "find", "skills", "a2a",
        # search_packs/install_pack: add a capability mid-task (third-party asks first).
        "packs",
    ],
    "demiurge": [
        "file_io", "shell", "python", "web", "git", "code", "repowise", "swarm", "fusion", "graph",
        "workspace", "notebooks", "instruments", "safety", "self", "decisions"
    ],
    "analyst": [
        "file_io", "web", "python", "git", "code", "graph", "instruments", "structured_ml",
        "workspace", "notebooks", "safety", "self", "decisions"
    ],
    "atlas": [
        "file_io", "web", "secrets", "git", "code", "fusion", "graph", "instruments",
        "workspace", "notebooks", "safety", "self", "decisions"
    ],
    "aither": ["file_io", "shell", "web", "git", "graph", "creative", "models", "fusion", "self",
               "decisions", "instruments", "browse", "find", "skills", "a2a", "packs"],
    "lyra": ["file_io", "shell", "web", "graph", "instruments", "workspace", "voice", "safety",
             "self", "decisions"],
    "hydra": [
        "file_io", "shell", "python", "git", "code", "repowise", "fusion", "graph", "instruments",
        "workspace", "safety", "self", "decisions"
    ],
    "prometheus": [
        "file_io", "shell", "secrets", "git", "workspace", "safety", "self", "decisions"
    ],
    "apollo": [
        "file_io", "shell", "python", "code", "repowise", "fusion", "graph", "instruments",
        "workspace", "safety", "self", "decisions"
    ],
    "athena": [
        "file_io", "web", "secrets", "code", "graph", "instruments", "workspace", "safety",
        "self", "decisions"
    ],
    "scribe": [
        "file_io", "web", "code", "repowise", "graph", "instruments", "workspace", "safety",
        "self", "decisions"
    ],
    "iris": ["file_io", "shell", "web", "creative", "workspace", "voice", "safety", "self", "decisions"],
    "muse": ["file_io", "web", "creative", "workspace", "voice", "safety", "self", "decisions"],
    "hera": ["file_io", "shell", "web", "git", "voice", "safety", "self", "decisions"],
    "demi": [
        "file_io", "shell", "python", "web", "git", "code", "repowise", "swarm", "fusion", "graph",
        "workspace", "notebooks", "safety", "self", "decisions"
    ],
    "vera": ["file_io", "shell", "web", "git", "code", "voice", "safety", "self", "decisions"],
    "saga": ["file_io", "shell", "web", "git", "creative", "voice", "safety", "self", "decisions"],
    "themis": ["file_io", "shell", "web", "git", "code", "safety", "self", "decisions"],
}


def _init_voice_tools():
    """Lazily populate the voice category.

    Voice tools are optional (require voice-local or voice-cloud extras).
    This function is called once at tool registration time.
    """
    if TOOL_CATEGORIES.get("voice"):
        return  # Already initialized
    try:
        # say_to_file (returns a path string), NOT say (returns raw bytes that would
        # be JSON-stringified into the model's context).
        from adk.builtin_tools_voice import (
            analyze_voice_emotion,
            hear,
            list_custom_voices,
            say_to_file,
            voice_verify,
        )
        TOOL_CATEGORIES["voice"] = [
            hear,
            say_to_file,
            voice_verify,
            list_custom_voices,
            analyze_voice_emotion,
        ]
        logger.info(
            "Voice tools initialized "
            "(hear, say_to_file, voice_verify, list_custom_voices, analyze_voice_emotion)"
        )
    except ImportError:
        logger.debug("Voice tools not available; voice category remains empty")
        TOOL_CATEGORIES["voice"] = []


def _init_formbridge_tools():
    """Lazily populate the formbridge category (local form automation).

    Redacting-by-construction tools — results carry field NAMES/counts/job
    ids, never captured values (see adk/formbridge/tools.py).
    """
    if TOOL_CATEGORIES.get("formbridge"):
        return  # Already initialized
    try:
        from adk.formbridge.tools import (
            formbridge_fill_form,
            formbridge_list_patients,
            formbridge_pack_health,
            formbridge_purge,
        )
        TOOL_CATEGORIES["formbridge"] = [
            formbridge_list_patients,
            formbridge_fill_form,
            formbridge_pack_health,
            formbridge_purge,
        ]
        logger.info("FormBridge tools initialized (list/fill/health/purge)")
    except ImportError:
        logger.debug("FormBridge tools not available; category remains empty")
        TOOL_CATEGORIES["formbridge"] = []


def _init_notebook_tools():
    """Lazily populate the notebooks category (Agent Notebook proxy tools).

    These proxy the Genesis /notebooks/* router — plan, run, inspect, and export
    ``.anb`` Agent Notebooks. They no-op cleanly if the module can't be imported.
    """
    if TOOL_CATEGORIES.get("notebooks"):
        return  # Already initialized
    try:
        from adk.notebook_tools import NOTEBOOK_TOOLS
        TOOL_CATEGORIES["notebooks"] = list(NOTEBOOK_TOOLS)
        # Notebook orchestration is code/analysis work.
        for fn in NOTEBOOK_TOOLS:
            TOOL_INTENT_CATEGORIES.setdefault(fn, ["code", "analysis"])
        logger.info("Agent Notebook tools initialized (%d tools)", len(NOTEBOOK_TOOLS))
    except ImportError:
        logger.debug("Notebook tools not available; notebooks category remains empty")
        TOOL_CATEGORIES["notebooks"] = []


def _init_decision_tools():
    """Lazily populate the decisions category (ask the owner, structured).

    This is the channel an ADK agent previously did not have. Standalone,
    ``escalate_to_human`` wrote a log line and returned "logged_locally" — the
    owner was never told anything. Cards are durable, they raise a window the
    owner can click, and the answer is delivered back to the raising session.
    """
    if TOOL_CATEGORIES.get("decisions"):
        return  # Already initialized
    try:
        from adk.decisions.agent_tools import DECISION_TOOLS
        TOOL_CATEGORIES["decisions"] = list(DECISION_TOOLS)
        for fn in DECISION_TOOLS:
            TOOL_INTENT_CATEGORIES.setdefault(fn, [])
        logger.info("Decision-card tools initialized (%d tools)", len(DECISION_TOOLS))
    except ImportError:
        logger.debug("Decision tools not available; decisions category remains empty")
        TOOL_CATEGORIES["decisions"] = []


def _init_persona_tools():
    """Lazily populate the persona category (desktop avatar bridge).

    Persona tools are optional (require local D:\\persona running on loopback).
    Fire-and-forget — if persona is unavailable, tools silently no-op.
    This function is called once at tool registration time.
    """
    if TOOL_CATEGORIES.get("persona"):
        return  # Already initialized
    try:
        from adk.persona import PERSONA_TOOLS
        TOOL_CATEGORIES["persona"] = list(PERSONA_TOOLS)
        for fn in PERSONA_TOOLS:
            TOOL_INTENT_CATEGORIES.setdefault(fn, [])
        logger.info("Persona tools initialized (%d tools)", len(PERSONA_TOOLS))
    except ImportError:
        logger.debug("Persona tools not available; persona category remains empty")
        TOOL_CATEGORIES["persona"] = []


def register_builtin_tools(
    agent: AitherAgent,
    categories: list[str] | None = None,
    auto: bool = True,
) -> int:
    """Register built-in tools on an agent.

    Args:
        agent: The AitherAgent to register tools on.
        categories: Specific categories to register. If None and auto=True,
                    picks based on agent identity name.
        auto: If True and categories is None, auto-detect from identity.

    Returns:
        Number of tools registered.
    """
    _init_graph_tools()  # lazily populate graph category
    _init_workspace_tools()  # lazily populate workspace category
    _init_voice_tools()  # lazily populate voice category
    _init_formbridge_tools()  # lazily populate formbridge category
    _init_notebook_tools()  # lazily populate notebooks category
    _init_persona_tools()  # lazily populate persona category
    _init_decision_tools()  # lazily populate decisions category
    # `relay` had an initialiser and no caller until 2026-08-19, so its three
    # tools were registered by nothing: written, imported, and unreachable.
    _init_relay_tools()  # lazily populate relay category
    _init_queue_tools()  # lazily populate queue category (awrun)
    _init_nest_tools()  # lazily populate nest category
    _init_browse_tools()  # lazily populate browse category (awbrowse)
    _init_find_tools()  # lazily populate find category (awfind)
    _init_instruments_tools()  # lazily populate instruments (awrecurse/awpredict/awrepl)

    if categories is None:
        # SCHEMA TAX. Measured 2026-09-21 with tiktoken: the daemon identity's 14
        # categories are 48-55 tools whose OpenAI schema is ~5.5k tokens, a third of a
        # 16,384-token slot, paid on EVERY call before a byte of the task. A named
        # toolpack (or explicit categories) in ADK_BUILTIN_TOOL_CATEGORIES narrows the
        # set for the whole process; unknown names are logged and dropped, never fatal.
        categories = categories_from_env(os.environ.get("ADK_BUILTIN_TOOL_CATEGORIES", ""))
    if categories is None and auto:
        # Unknown identities get a minimal, fully-local default. "workspace"
        # tools call a workspace-intelligence service and aren't useful to an
        # unknown standalone agent, so they're opt-in per named identity only.
        # "decisions" IS in the minimal set: an agent that cannot reach its owner
        # has to guess, and a wrong guess is what the whole channel exists to
        # prevent. It needs nothing but the filesystem.
        categories = IDENTITY_DEFAULTS.get(agent.name, ["file_io", "web", "decisions"])

    if categories is None:
        # The full-category fallback (auto=False with no env) is NOT an opt-in:
        # "strata" sits in TOOL_CATEGORIES only so an explicit category name
        # resolves, so it must be dropped here or every full registration would
        # bind the artifact registry without the agent ever asking for it.
        categories = [c for c in TOOL_CATEGORIES if c != "strata"]

    # A process-wide opt-in rather than a per-call-site flag (same shape as
    # AITHER_BACKGROUND_TOOLS). No identity defaults to strata: an agent that
    # never asked for the artifact registry does not pay its schema tokens.
    if strata_tools_enabled() and "strata" not in categories:
        categories = [*categories, "strata"]

    count = 0
    for cat in categories:
        if cat == "self":
            # Closure-based registration — each agent gets its own bound copies.
            count += register_self_tools(agent)
            continue
        if cat == "storage":
            # Closure-based too: suggest_deletion is bound to THIS agent's name
            # (suggested_by is never a model-filled argument), and the agent's
            # scratch dir is registered live for awstorage sweeps while it runs.
            from adk.storage_tools import register_storage_tools

            count += register_storage_tools(agent)
            continue
        if cat == "packs":
            # Closure-based: install_pack activates onto THIS agent.
            from adk.pack_tools import register_pack_tools

            count += register_pack_tools(agent)
            continue
        if cat == "strata":
            # Closure-based: the tenant is bound from THIS agent's identity, so no
            # tool argument can point a call at another tenant's namespace.
            count += _register_strata_tools(agent)
            continue
        if cat == "desktop":
            from adk.desktop.tools import register_desktop_tools

            count += register_desktop_tools(agent)
            continue
        fns = TOOL_CATEGORIES.get(cat)
        if fns is None:
            # Unknown category — try loading as a tool pack ID
            count += register_tool_packs(agent, pack_ids=[cat])
            continue
        for fn in fns:
            intent_cats = TOOL_INTENT_CATEGORIES.get(fn, [])
            agent._tools.register(fn, intent_categories=intent_cats)
            count += 1

    if count:
        logger.info("Registered %d built-in tools (%s) on agent %s",
                     count, ", ".join(categories), agent.name)
    return count


_LAZY_INITS = (
    "_init_graph_tools", "_init_workspace_tools", "_init_voice_tools",
    "_init_formbridge_tools", "_init_notebook_tools", "_init_persona_tools",
    "_init_decision_tools", "_init_relay_tools", "_init_queue_tools", "_init_nest_tools",
    "_init_browse_tools", "_init_find_tools", "_init_instruments_tools",
)


def get_builtin_registry():
    """A fresh ``ToolRegistry`` holding every flat built-in tool (all categories).

    For listing (``adk tools list``) and inspection. Closure categories (``self``,
    ``storage``, ``strata``, ``packs``) bind to one live agent and are not included.

    Returns:
        adk.tools.ToolRegistry: a registry no agent shares.
    """
    from adk.tools import ToolRegistry

    for name in _LAZY_INITS:
        try:
            globals()[name]()
        except Exception:  # noqa: BLE001 - one optional category never hides the rest
            logger.debug("builtin registry: %s failed", name, exc_info=True)
    reg = ToolRegistry()
    for fns in TOOL_CATEGORIES.values():
        for fn in fns:
            try:
                reg.register(fn, intent_categories=TOOL_INTENT_CATEGORIES.get(fn, []))
            except Exception:  # noqa: BLE001 - an unintrospectable fn is skipped, logged
                logger.debug("builtin registry: cannot register %r", fn, exc_info=True)
    return reg


def register_tool_packs(
    agent: AitherAgent,
    pack_ids: list[str] | None = None,
    packs_dir: str | None = None,
) -> int:
    """Discover and register ToolPack tools on an ADK agent.

    Args:
        agent: The AitherAgent to register tools on.
        pack_ids: Specific pack IDs to load. If None, loads all discovered.
        packs_dir: Additional directory to scan for packs.

    Returns:
        Number of tools registered.
    """
    try:
        from pathlib import Path as _P

        # Tool-pack loading is an optional add-on (adk.tool_pack_loader).
        # Standalone agents without it run with their built-in tools.
        try:
            from adk.tool_pack_loader import get_tool_pack_loader
        except ImportError:
            logger.debug("Tool-pack loader not installed; skipping pack load")
            return 0

        extra = [_P(packs_dir)] if packs_dir else []
        loader = get_tool_pack_loader(extra_dirs=extra)
        loader.discover()
        manifests = loader.load_packs(pack_ids) if pack_ids else list(loader._manifests.values())
        count = 0
        for manifest in manifests:
            allowed, denial = loader.check_license(manifest)
            if not allowed:
                logger.info("Pack %s denied: %s", manifest.id, denial)
                continue
            count += loader.register_on_adk_agent(manifest, agent)
        if count:
            logger.info("Registered %d tool-pack tools on agent %s", count, agent.name)
        return count
    except Exception as exc:
        logger.warning("Tool pack registration failed: %s", exc)
        return 0
