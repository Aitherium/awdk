"""Multi-account Antigravity (`agy`) isolation and quota routing via ``agy-swap-rs``.

``agy-swap-rs`` (https://crates.io/crates/agy-swap-rs) manages a local multi-account
OAuth vault under ``~/.config/agy-swap-rs`` and runs concurrent isolated ``agy``
sessions via per-account overlay ``HOME`` directories without mutating ``~/.gemini``.

This module gives ``awsh`` (harness registry, session manager, HTTP daemon, CLI,
and MCP tools) a single, zero-dependency wrapper over ``agy-swap-rs --json``.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Optional

INSTALL_HINT = "cargo install agy-swap-rs"
AUTO_SELECTORS = frozenset({"auto", "best", "recommend"})
VALID_FAMILIES = frozenset({"", "gemini", "claude", "gpt", "argon"})

#: Safe account selector: slot number, alias, or email (never starts with '-').
_SAFE_SELECTOR_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._@:+-]{0,127}$")


class AgySwapError(RuntimeError):
    """Raised when ``agy-swap-rs`` is unavailable or rejects an account operation."""


def find_agy_swap_binary() -> Optional[str]:
    """Return absolute path to ``agy-swap-rs``, or None when not installed."""
    override = (os.environ.get("AITHER_AGY_SWAP_BIN") or "").strip()
    if override:
        if os.path.isfile(override):
            return override
        found = shutil.which(override)
        if found:
            return found

    found = shutil.which("agy-swap-rs")
    if found:
        return found

    exe = "agy-swap-rs.exe" if sys.platform == "win32" else "agy-swap-rs"
    candidates = [
        Path.home() / ".cargo" / "bin" / exe,
        Path.home() / ".local" / "bin" / exe,
        Path("/usr/local/bin") / exe,
    ]
    for candidate in candidates:
        if candidate.is_file():
            return str(candidate)
    return None


def find_agy_binary() -> Optional[str]:
    """Return absolute path to the ``agy`` CLI binary if installed, else None."""
    override = (os.environ.get("AITHER_AGY_BIN") or "").strip()
    if override:
        if os.path.isfile(override):
            return override
        found = shutil.which(override)
        if found:
            return found

    found = shutil.which("agy")
    if found:
        return found

    exe = "agy.exe" if sys.platform == "win32" else "agy"
    for candidate in (
        Path.home() / ".local" / "bin" / exe,
        Path.home() / ".gemini" / "antigravity" / "bin" / exe,
    ):
        if candidate.is_file():
            return str(candidate)
    return None


def validate_account_selector(selector: str) -> str:
    """Validate an explicit ``agy-swap-rs`` account selector (slot, alias, or email)."""
    clean = (selector or "").strip()
    if not clean:
        raise AgySwapError("account selector must not be empty")
    if not _SAFE_SELECTOR_RE.match(clean):
        raise AgySwapError(
            f"invalid agy-swap-rs account selector {selector!r}; "
            "expected a slot number, alias, email, or 'auto'"
        )
    return clean


def _validate_family(family: str) -> str:
    clean = (family or "").strip().lower()
    if clean not in VALID_FAMILIES:
        raise AgySwapError(
            f"invalid model family {family!r}; expected one of: gemini, claude, gpt, argon"
        )
    return clean


def run_json(
    argv_tail: list[str],
    *,
    timeout: float = 15.0,
    binary: Optional[str] = None,
) -> dict[str, Any]:
    """Invoke ``agy-swap-rs <argv_tail> --json`` and return the parsed JSON envelope."""
    exe = binary or find_agy_swap_binary()
    if not exe:
        return {
            "ok": False,
            "installed": False,
            "error": "agy-swap-rs is not installed on this host",
            "install_hint": INSTALL_HINT,
        }

    cmd = [exe, *argv_tail]
    if "--json" not in cmd:
        cmd.append("--json")

    try:
        proc = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
            encoding="utf-8",
            errors="replace",
        )
    except subprocess.TimeoutExpired:
        return {
            "ok": False,
            "installed": True,
            "binary": exe,
            "error": f"agy-swap-rs timed out after {timeout:.0f}s",
        }
    except OSError as exc:
        return {
            "ok": False,
            "installed": True,
            "binary": exe,
            "error": f"failed to execute agy-swap-rs: {exc}",
        }

    raw_out = (proc.stdout or "").strip()
    raw_err = (proc.stderr or "").strip()
    parsed: Any = None
    if raw_out:
        try:
            parsed = json.loads(raw_out)
        except ValueError:
            parsed = None

    if isinstance(parsed, dict):
        parsed.setdefault("installed", True)
        parsed.setdefault("binary", exe)
        if proc.returncode != 0 and parsed.get("ok") is not False:
            parsed["ok"] = False
            parsed.setdefault("exit_code", proc.returncode)
            if raw_err:
                parsed.setdefault("stderr", raw_err)
        return parsed

    return {
        "ok": proc.returncode == 0,
        "installed": True,
        "binary": exe,
        "exit_code": proc.returncode,
        "stdout": raw_out,
        "stderr": raw_err,
        "error": raw_err or raw_out or f"agy-swap-rs exited {proc.returncode}",
    }


def status(*, binary: Optional[str] = None) -> dict[str, Any]:
    return run_json(["status"], binary=binary)


def list_accounts(
    *,
    tag: str = "",
    refresh: bool = False,
    binary: Optional[str] = None,
) -> dict[str, Any]:
    args = ["list"]
    if tag.strip():
        args += ["--tag", tag.strip()]
    if refresh:
        args.append("--refresh")
    return run_json(args, binary=binary)


def limits(
    *,
    account: str = "",
    family: str = "",
    refresh: bool = False,
    binary: Optional[str] = None,
) -> dict[str, Any]:
    args = ["limits"]
    fam = _validate_family(family)
    if fam:
        args += ["--family", fam]
    if refresh:
        args.append("--refresh")
    else:
        args.append("--no-refresh")
    if account.strip():
        clean = validate_account_selector(account)
        args.append(clean)
    return run_json(args, timeout=30.0 if refresh else 15.0, binary=binary)


def recommend(
    *,
    family: str = "",
    apply: bool = False,
    refresh: bool = False,
    binary: Optional[str] = None,
) -> dict[str, Any]:
    args = ["recommend"]
    fam = _validate_family(family)
    if fam:
        args += ["--family", fam]
    if apply:
        args.append("--apply")
    if refresh:
        args.append("--refresh")
    return run_json(args, timeout=30.0 if refresh else 15.0, binary=binary)


def resolve_route(
    *,
    family: str = "",
    fallback_strategy: str = "",
    refresh: bool = False,
    binary: Optional[str] = None,
) -> dict[str, Any]:
    args = ["resolve-route"]
    fam = _validate_family(family)
    if fam:
        args += ["--family", fam]
    if fallback_strategy.strip():
        args += ["--fallback-strategy", fallback_strategy.strip()]
    if refresh:
        args.append("--refresh")
    return run_json(args, timeout=30.0 if refresh else 15.0, binary=binary)


def rotate_after_failure(
    *,
    account: str = "",
    family: str = "",
    reason: str = "",
    cooldown_minutes: int = 0,
    force_switch: bool = False,
    refresh: bool = False,
    binary: Optional[str] = None,
) -> dict[str, Any]:
    args = ["rotate-after-failure"]
    if account.strip():
        args += ["--use-account", validate_account_selector(account)]
    fam = _validate_family(family)
    if fam:
        args += ["--family", fam]
    if reason.strip():
        args += ["--reason", reason.strip()]
    if cooldown_minutes > 0:
        args += ["--cooldown-minutes", str(int(cooldown_minutes))]
    if force_switch:
        args.append("--force-switch")
    if refresh:
        args.append("--refresh")
    return run_json(args, timeout=30.0 if refresh else 15.0, binary=binary)


def switch_account(
    account: str,
    *,
    force: bool = False,
    binary: Optional[str] = None,
) -> dict[str, Any]:
    clean = validate_account_selector(account)
    args = ["switch", "--use-account", clean]
    if force:
        args.append("--force")
    return run_json(args, binary=binary)


def next_account(
    *,
    family: str = "",
    force: bool = False,
    refresh: bool = False,
    binary: Optional[str] = None,
) -> dict[str, Any]:
    args = ["next"]
    fam = _validate_family(family)
    if fam:
        args += ["--family", fam]
    if force:
        args.append("--force")
    if refresh:
        args.append("--refresh")
    return run_json(args, timeout=30.0 if refresh else 15.0, binary=binary)


def _extract_account_selector(payload: Any) -> str:
    """Pull a concrete slot/alias/email selector out of an ``agy-swap-rs`` JSON reply."""
    if not isinstance(payload, dict):
        return ""
    data = payload.get("data") if isinstance(payload.get("data"), dict) else payload

    # Direct scalar keys first.
    for key in (
        "account",
        "selected_account",
        "recommended_account",
        "target_account",
        "active_account",
        "alias",
        "email",
        "slot",
    ):
        val = data.get(key)
        if isinstance(val, int) and val > 0:
            return str(val)
        if isinstance(val, str) and val.strip():
            return val.strip()
        if isinstance(val, dict):
            nested = _extract_account_selector(val)
            if nested:
                return nested

    # Nested candidate / route objects.
    for key in ("route", "selected", "recommended", "candidate", "active"):
        nested_obj = data.get(key)
        if isinstance(nested_obj, dict):
            nested = _extract_account_selector(nested_obj)
            if nested:
                return nested

    # Fallback: first account in a list payload.
    accounts = data.get("accounts")
    if isinstance(accounts, list) and accounts:
        for item in accounts:
            if isinstance(item, dict):
                nested = _extract_account_selector(item)
                if nested:
                    return nested
    return ""


def resolve_account(
    selector: str,
    *,
    family: str = "",
    refresh: bool = False,
    binary: Optional[str] = None,
) -> str:
    """Resolve ``selector`` to a concrete ``agy-swap-rs`` account (<slot|alias|email>).

    When ``selector`` is ``"auto"``, ``"best"``, or ``"recommend"``, queries
    ``agy-swap-rs resolve-route`` (falling back to ``recommend`` and ``status``)
    so callers can spawn isolated sessions on the healthiest quota pool.
    """
    raw = (selector or "").strip()
    if not raw:
        raise AgySwapError("account selector must not be empty")

    exe = binary or find_agy_swap_binary()
    if not exe:
        raise AgySwapError(
            f"agy-swap-rs is required for account={raw!r} isolation; install with: {INSTALL_HINT}"
        )

    if raw.lower() not in AUTO_SELECTORS:
        return validate_account_selector(raw)

    for probe in (
        lambda: resolve_route(family=family, refresh=refresh, binary=exe),
        lambda: recommend(family=family, refresh=refresh, binary=exe),
        lambda: status(binary=exe),
    ):
        res = probe()
        if res.get("ok"):
            picked = _extract_account_selector(res)
            if picked:
                return validate_account_selector(picked)

    raise AgySwapError(
        "agy-swap-rs has no eligible accounts configured for account='auto'; "
        "run `agy-swap-rs import-current` or `agy-swap-rs add` first"
    )


def build_isolated_argv(
    account: str,
    agy_args: list[str],
    *,
    agy_swap_bin: Optional[str] = None,
    agy_bin: Optional[str] = None,
    dir_path: str = "",
) -> list[str]:
    """Build argv to launch ``agy`` inside an isolated per-account overlay HOME."""
    clean_account = validate_account_selector(account)
    exe = agy_swap_bin or find_agy_swap_binary() or "agy-swap-rs"
    argv = [exe, "run", "--use-account", clean_account]
    if dir_path:
        argv += ["--dir", dir_path]
    target = agy_bin if agy_bin is not None else (find_agy_binary() or "")
    if target:
        argv += ["--target", target]
    argv.append("--")
    argv.extend(agy_args)
    return argv


def summary(*, refresh: bool = False, family: str = "", binary: Optional[str] = None) -> dict[str, Any]:
    """Combined health/accounts/limits snapshot for ``GET /antigravity/accounts``."""
    exe = binary or find_agy_swap_binary()
    if not exe:
        return {
            "ok": False,
            "installed": False,
            "binary": "",
            "install_hint": INSTALL_HINT,
            "status": None,
            "accounts": [],
            "limits": None,
        }
    st = status(binary=exe)
    lst = list_accounts(refresh=refresh, binary=exe)
    lim = limits(family=family, refresh=refresh, binary=exe) if (refresh or family) else None
    accounts = []
    if isinstance(lst.get("data"), dict) and isinstance(lst["data"].get("accounts"), list):
        accounts = lst["data"]["accounts"]
    elif isinstance(lst.get("accounts"), list):
        accounts = lst["accounts"]
    return {
        "ok": bool(st.get("ok", False)),
        "installed": True,
        "binary": exe,
        "agy_binary": find_agy_binary() or "",
        "status": st.get("data") if isinstance(st.get("data"), dict) else st,
        "accounts": accounts,
        "limits": (lim.get("data") if isinstance(lim, dict) and isinstance(lim.get("data"), dict) else lim),
    }
