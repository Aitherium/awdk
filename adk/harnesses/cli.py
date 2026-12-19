"""``adk shell`` — drive the shell-of-shells from a terminal.

Everything here is a CLIENT of the daemon, never an in-process shortcut. That
is deliberate: if the CLI created sessions in its own process they would vanish
when it exited and would be invisible to the browser. Going through the daemon
is what makes ``adk harness list`` on the desktop show the session you started
from aitherium.com on your phone.
"""

from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.request
from typing import Any, Optional
from urllib.parse import urlsplit

from adk.harnesses.daemon import (
    DEFAULT_HOST,
    DEFAULT_PORT,
    resolve_token,
    resolve_windows_bind_port,
)

_LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "::1")
DEFAULT_AUTOSTART_TIMEOUT_S = float(
    os.environ.get("AITHER_HARNESS_AUTOSTART_TIMEOUT", "20.0") or "20.0"
)


def _base_url(args: Any) -> str:
    explicit = getattr(args, "url", "") or os.environ.get("AITHER_HARNESS_URL", "")
    if explicit:
        return explicit.rstrip("/")
    port, _ = resolve_windows_bind_port(0)
    return f"http://{DEFAULT_HOST}:{port}"


def is_local_loopback_url(url: str) -> bool:
    """True only when *url* targets a local loopback host (never auto-start remote hosts)."""
    parts = urlsplit(url)
    host = (parts.hostname or "").strip().lower()
    return parts.scheme in ("http", "https") and host in _LOOPBACK_HOSTS


def _autostart_enabled(args: Any) -> bool:
    """Whether a local loopback daemon may be reconciled on cold start."""
    if getattr(args, "no_auto_start", False):
        return False
    if getattr(args, "auto_start", False):
        return True
    no_env = (os.environ.get("AITHER_HARNESS_NO_AUTOSTART") or "").strip().lower()
    if no_env in ("1", "true", "yes", "on"):
        return False
    env = (os.environ.get("AITHER_HARNESS_AUTOSTART") or "").strip().lower()
    if env in ("0", "false", "no", "off"):
        return False
    return True


def ensure_local_daemon(args: Any, *, timeout_s: float = DEFAULT_AUTOSTART_TIMEOUT_S) -> tuple[bool, str]:
    """Ensure the local loopback harness daemon is running via the native ``adk.up`` lane.

    Refuses to spawn when ``--url`` / ``AITHER_HARNESS_URL`` points off loopback.
    Zero hand-rolled shell scripts: delegates spawn + health wait to ``adk.up``.
    """
    base = _base_url(args)
    if not is_local_loopback_url(base):
        return False, f"refusing to auto-start non-loopback daemon URL: {base}"
    parts = urlsplit(base)
    host = parts.hostname or DEFAULT_HOST
    port = parts.port or DEFAULT_PORT
    health_url = f"{base}/health"

    from adk.up import _run_dir, _spawn_detached, _wait_health, probe_http

    ok, detail = probe_http(health_url, timeout=1.0)
    if ok:
        return True, f"already running ({detail})"

    argv = [
        sys.executable,
        "-m",
        "adk.harnesses.daemon",
        "--host",
        host,
        "--port",
        str(port),
    ]
    extra_env: dict[str, str] = {}
    if not os.environ.get("AITHER_ADK_URL", "").strip():
        ok_9001, _ = probe_http("http://127.0.0.1:9001/health", timeout=0.6)
        if not ok_9001:
            ok_8099, _ = probe_http("http://127.0.0.1:8099/health", timeout=0.6)
            if ok_8099:
                extra_env["AITHER_ADK_URL"] = "http://127.0.0.1:8099"
    if not os.environ.get("AITHER_GENESIS_URL", "").strip():
        ok_gen_https, _ = probe_http("https://127.0.0.1:8001/health", timeout=0.6)
        if ok_gen_https:
            extra_env["AITHER_GENESIS_URL"] = "https://127.0.0.1:8001"
    pid_path = _run_dir() / ("awsh-daemon.pid" if port == DEFAULT_PORT else f"awsh-daemon-{port}.pid")
    spawned, spawn_detail = _spawn_detached(argv, pid_path, env=extra_env or None)
    if not spawned:
        return False, f"failed to spawn harness daemon: {spawn_detail}"
    up_now, wait_detail = _wait_health(health_url, timeout_s=timeout_s)
    if up_now:
        return True, f"started ({spawn_detail}; {wait_detail})"
    return False, f"daemon did not become healthy within {timeout_s:.1f}s ({spawn_detail}; {wait_detail})"


def _request(
    args: Any,
    path: str,
    method: str = "GET",
    body: Optional[dict[str, Any]] = None,
    timeout: float = 60.0,
    *,
    allow_autostart: bool = True,
) -> tuple[int, Any]:
    base = _base_url(args)
    url = base + path
    data = json.dumps(body).encode("utf-8") if body is not None else None

    def _once() -> tuple[int, Any]:
        req = urllib.request.Request(url, method=method)
        req.add_header("Authorization", f"Bearer {resolve_token(getattr(args, 'token', ''))}")
        if data is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, data, timeout=timeout) as response:
                return response.status, json.loads(response.read() or b"{}")
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read().decode("utf-8", "replace")
        except urllib.error.URLError as exc:
            return 0, f"cannot reach harness daemon at {url}: {exc.reason}"

    status, payload = _once()
    if status == 0 and allow_autostart and _autostart_enabled(args) and is_local_loopback_url(base):
        started, detail = ensure_local_daemon(args)
        if started:
            print(f"[adk harness] {detail} on {base}", file=sys.stderr)
            return _once()
        payload = f"{payload} (auto-start failed: {detail})"
    return status, payload


def _die_if_down(status: int, payload: Any) -> None:
    """A dead daemon must say so, not print an empty list that reads as 'none'."""
    if status == 0:
        print(payload, file=sys.stderr)
        print("Start it with:  adk harness ensure  (or: adk harness up / adk harness serve)", file=sys.stderr)
        raise SystemExit(2)
    if status >= 400:
        print(f"HTTP {status}: {payload}", file=sys.stderr)
        raise SystemExit(1)


def cmd_shell(args: Any) -> int:
    command = getattr(args, "shell_command", None)
    if command in (None, "help"):
        _print_help()
        return 0
    handler = {
        "serve": _cmd_serve,
        "ensure": _cmd_ensure,
        "health": _cmd_health,
        "status": _cmd_health,
        "harnesses": _cmd_harnesses,
        "agents": _cmd_agents,
        "skills": _cmd_skills,
        "profiles": _cmd_profiles,
        "list": _cmd_list,
        "new": _cmd_new,
        "send": _cmd_send,
        "attach": _cmd_attach,
        "kill": _cmd_kill,
        "wrap": _cmd_wrap,
        "agy-accounts": _cmd_agy_accounts,
        "tell": _cmd_tell,
        "mod": _cmd_mod,
        "pair": _cmd_pair,
        "parts": _cmd_parts,
        "install": _cmd_install,
        "up": _cmd_up,
    }.get(command)
    if handler is None:
        print(f"Unknown subcommand: {command}", file=sys.stderr)
        _print_help()
        return 2
    return handler(args)


def _cmd_ensure(args: Any) -> int:
    """Idempotently start and verify the local loopback harness daemon."""
    timeout_s = float(getattr(args, "timeout", DEFAULT_AUTOSTART_TIMEOUT_S) or DEFAULT_AUTOSTART_TIMEOUT_S)
    ok, detail = ensure_local_daemon(args, timeout_s=timeout_s)
    if getattr(args, "json", False):
        print(json.dumps({"ok": ok, "url": _base_url(args), "detail": detail}, indent=2))
    else:
        print(f"harness daemon ({_base_url(args)}): {'UP' if ok else 'DOWN'} — {detail}")
    return 0 if ok else 2


def _cmd_health(args: Any) -> int:
    """Read-only probe of the harness daemon (never auto-starts; exits 2 when unreachable)."""
    base = _base_url(args)
    status, payload = _request(args, "/health", timeout=3.0, allow_autostart=False)
    ok = status == 200
    if getattr(args, "json", False):
        out = {
            "ok": ok,
            "url": base,
            "status": status,
            "health": payload if isinstance(payload, dict) else None,
            "error": None if ok else str(payload),
        }
        print(json.dumps(out, indent=2))
    elif ok:
        print(f"harness daemon UP at {base}")
    else:
        print(f"harness daemon DOWN at {base}: {payload}", file=sys.stderr)
        print("Start it with:  adk harness ensure  (or: adk harness up)", file=sys.stderr)
    return 0 if ok else 2


def _cmd_parts(args: Any) -> int:
    """The composed harness as this machine has it. No daemon involved."""
    from adk.harness_parts import main as parts_main
    return parts_main(["--json"] if getattr(args, "json", False) else [])


def _cmd_install(args: Any) -> int:
    """Install missing composed umbrella bricks via uv tool / pip."""
    from adk.harness_parts import install_main

    argv: list[str] = []
    if getattr(args, "dry_run", False):
        argv.append("--dry-run")
    if getattr(args, "upgrade", False):
        argv.append("--upgrade")
    if getattr(args, "only", ""):
        argv += ["--only", str(args.only)]
    if getattr(args, "installer", ""):
        argv += ["--installer", str(args.installer)]
    if getattr(args, "yes", False):
        argv.append("--yes")
    if getattr(args, "json", False):
        argv.append("--json")
    return install_main(argv)


def _cmd_up(args: Any) -> int:
    """Bring up the local Aither World harness stack (bricks, daemons, agent plugins)."""
    from adk.up import cmd_up
    return cmd_up(args)


def _cmd_pair(args: Any) -> int:
    """Awconnect pairing: approve a code, list pending pairings, revoke all."""
    action = getattr(args, "pair_action", "") or "pending"
    if action == "approve":
        code = (getattr(args, "code", "") or "").strip()
        if not code:
            print("usage: adk harness pair approve <code>", file=sys.stderr)
            return 2
        status, payload = _request(args, "/pair/approve", "POST", {"code": code})
        _die_if_down(status, payload)
        print(f"approved awconnect pairing for {payload.get('origin', '?')}")
        return 0
    if action == "revoke":
        status, payload = _request(args, "/pair/revoke", "POST", {})
        _die_if_down(status, payload)
        print(f"revoked {payload.get('revoked', 0)} awconnect token(s)")
        return 0
    status, payload = _request(args, "/pair/pending")
    _die_if_down(status, payload)
    rows = payload.get("pending") or []
    if not rows:
        print("no pending pairings")
    for row in rows:
        print(f"{row['code']}  {row['status']:9} {row['expires_in']:>4}s  {row['origin']}")
    return 0


def _cmd_mod(args: Any) -> int:
    """The Claude Code mod: install, remove, or say what state it is in."""
    from adk.harnesses import mod

    action = getattr(args, "mod_action", "") or "status"
    if action == "smoke":
        from adk.harnesses.mod_smoke import smoke

        return smoke(getattr(args, "harness", "") or "opencode")
    run = {"status": mod.status, "install": mod.install, "uninstall": mod.uninstall}[action]
    result = run()
    print(json.dumps(result, indent=2))
    if action == "status":
        return 0 if result["active"] else 1
    return 0 if result.get("ok") else 1


def _cmd_serve(args: Any) -> int:
    from adk.harnesses.daemon import serve

    return serve(
        host=getattr(args, "host", "") or "",
        port=int(getattr(args, "port", 0) or 0),
        token=getattr(args, "token", "") or "",
    )


def _cmd_harnesses(args: Any) -> int:
    versions = "true" if bool(getattr(args, "versions", False)) else "false"
    status, payload = _request(args, f"/harnesses?versions={versions}")
    _die_if_down(status, payload)
    print(f"{'ID':12} {'INSTALLED':10} {'TRANSPORT':17} DESCRIPTION")
    for h in payload["harnesses"]:
        mark = "yes" if h["installed"] else "NO"
        print(f"{h['id']:12} {mark:10} {h['transport']:17} {h['description']}")
        if not h["installed"] and h.get("install_hint"):
            print(f"{'':12} {'':10} {'':17} -> {h['install_hint']}")
    return 0


def _cmd_agents(args: Any) -> int:
    status, payload = _request(args, "/agents")
    _die_if_down(status, payload)
    for a in payload["agents"]:
        print(f"{a['id']:12} {a['label']:14} {a['role']}")
    return 0


def _cmd_skills(args: Any) -> int:
    cwd = os.path.abspath(getattr(args, "cwd", "") or os.getcwd())
    status, payload = _request(args, "/skills?cwd=" + _quote(cwd))
    _die_if_down(status, payload)
    for s in payload["skills"]:
        print(f"{s['name']:28} {s['kind']:8} {s['description'][:70]}")
    for name, paths in (payload.get("collisions") or {}).items():
        print(f"collision {name}: {' | '.join(paths)}")
    return 0


def _quote(s: str) -> str:
    from urllib.parse import quote

    return quote(s, safe="")


def _cmd_profiles(args: Any) -> int:
    status, payload = _request(args, "/profiles")
    _die_if_down(status, payload)
    for p in payload["profiles"]:
        window = f"{p['context_window']:,}" if p.get("context_window") else "-"
        print(f"{p['id']:28} {p.get('transport',''):8} {window:>10}  {p.get('description','')}")
    return 0


def _cmd_list(args: Any) -> int:
    status, payload = _request(args, "/sessions")
    _die_if_down(status, payload)
    sessions = payload["sessions"]
    if not sessions:
        print("No sessions. Start one:  adk harness new --harness claude")
        return 0
    print(f"{'ID':18} {'HARNESS':10} {'STATE':9} {'TURNS':>5}  TITLE")
    for s in sessions:
        print(f"{s['id']:18} {s['harness']:10} {s['state']:9} {s['turn']:>5}  {s['title']}")
    return 0


def _cmd_new(args: Any) -> int:
    body = {
        "harness": getattr(args, "harness", "claude"),
        "cwd": os.path.abspath(getattr(args, "cwd", "") or os.getcwd()),
        "model_profile": getattr(args, "model_profile", "") or "",
        "model": getattr(args, "model", "") or "",
        "permission_mode": getattr(args, "permission_mode", "") or "",
        "title": getattr(args, "title", "") or "",
        "agent": getattr(args, "agent", "") or "",
        "skill": getattr(args, "skill", "") or "",
        "skill_arguments": getattr(args, "skill_arguments", "") or "",
        "target": getattr(args, "target", "") or "",
        "account": getattr(args, "account", "") or "",
        "participants": [p for p in (getattr(args, "participants", "") or "").split(",") if p],
        "extra_args": [str(a) for a in (getattr(args, "extra_args", None) or [])],
    }
    status, payload = _request(args, "/sessions", "POST", body)
    _die_if_down(status, payload)
    print(payload["id"])
    if getattr(args, "attach", False):
        args.session_id = payload["id"]
        return _cmd_attach(args)
    return 0


def _cmd_tell(args: Any) -> int:
    """Say something to ONE named session, as a complete turn.

    ``adk.harnesses.tell`` has been a finished resolve -> record -> deliver -> echo
    loop since the peer-integration program; measured 2026-09-19 it was dispatched
    NOWHERE (this table listed ``wrap`` and not ``tell``; zero importers), so the verb
    existed only as a file. Imported lazily: it pulls the relay client, and the rest
    of this CLI must keep working on a box with no relay.
    """
    from adk.harnesses.tell import cmd_tell

    return cmd_tell(args)


def _cmd_send(args: Any) -> int:
    status, payload = _request(
        args, f"/sessions/{args.session_id}/input", "POST", {"text": args.text}
    )
    _die_if_down(status, payload)
    return 0


def _cmd_kill(args: Any) -> int:
    status, payload = _request(args, f"/sessions/{args.session_id}", "DELETE")
    _die_if_down(status, payload)
    print(f"stopped {args.session_id} (exit {payload.get('exit_code')})")
    return 0


def _cmd_agy_accounts(args: Any) -> int:
    """Inspect or rotate Antigravity accounts managed by ``agy-swap-rs``."""
    action = (getattr(args, "agy_action", "") or "summary").strip().lower()
    refresh = bool(getattr(args, "refresh", False))
    family = (getattr(args, "family", "") or "").strip()
    if action == "summary":
        qs = []
        if refresh:
            qs.append("refresh=true")
        if family:
            qs.append(f"family={_quote(family)}")
        path = "/antigravity/accounts" + (f"?{'&'.join(qs)}" if qs else "")
        status, payload = _request(args, path)
    else:
        body = {
            "action": action,
            "account": (getattr(args, "account", "") or "").strip(),
            "family": family,
            "reason": (getattr(args, "reason", "") or "").strip(),
            "refresh": refresh,
            "force": bool(getattr(args, "force", False)),
            "apply": bool(getattr(args, "apply", False)),
        }
        status, payload = _request(args, "/antigravity/accounts", "POST", body)
    _die_if_down(status, payload)
    print(json.dumps(payload, indent=2))
    return 0 if payload.get("ok", True) else 1


def _cmd_wrap(args: Any) -> int:
    """Bridge this terminal's stdin/stdout to a daemon session.

    The parser has advertised ``wrap`` since the subcommand was added, but it was
    never registered in the dispatch table below — so it answered "Unknown
    subcommand: wrap" and exited 2 while `--help` listed it as available. The
    bridge itself (:class:`DaemonPtyBridge`) was complete the whole time.
    """
    from urllib.parse import urlsplit

    from adk.harnesses.wrap import DaemonPtyBridge

    parts = urlsplit(_base_url(args))
    bridge = DaemonPtyBridge(
        host=parts.hostname or DEFAULT_HOST,
        port=parts.port or DEFAULT_PORT,
        token=getattr(args, "token", "") or "",
    )
    return bridge.run(
        harness=getattr(args, "harness", "") or "claude",
        cwd=getattr(args, "cwd", "") or "",
        model=getattr(args, "model", "") or "",
        resume_session_id=getattr(args, "resume", "") or "",
        title=getattr(args, "title", "") or "",
    )


def _cmd_attach(args: Any) -> int:
    """Follow a session's event stream until it completes a turn or exits."""
    cursor = int(getattr(args, "since", 0) or 0)
    idle_since = time.time()
    follow = bool(getattr(args, "follow", False))
    while True:
        status, payload = _request(args, f"/sessions/{args.session_id}/events?since={cursor}")
        _die_if_down(status, payload)
        for event in payload["events"]:
            cursor = event["seq"]
            idle_since = time.time()
            _render(event)
            if event["kind"] == "session.exited":
                return 0
            if event["kind"] == "turn.completed" and not follow:
                return 0
        if payload["state"] in ("exited", "failed"):
            return 0
        if not follow and time.time() - idle_since > 900:
            print("(no events for 15 minutes; detaching)", file=sys.stderr)
            return 0
        time.sleep(0.3)


def _render(event: dict[str, Any]) -> None:
    kind = event["kind"]
    who = event.get("data", {}).get("participant") or ""
    prefix = f"[{who}] " if who else ""
    if kind == "text.delta":
        sys.stdout.write(prefix + event["text"])
        sys.stdout.flush()
    elif kind == "thinking.delta":
        sys.stdout.write(f"\033[2m{event['text']}\033[0m")
        sys.stdout.flush()
    elif kind == "tool.call":
        print(f"\n\033[36m→ {event['tool']}\033[0m")
    elif kind == "tool.result":
        state = "error" if event["data"].get("is_error") else "ok"
        print(f"\033[36m← {event.get('tool') or 'tool'} ({state})\033[0m")
    elif kind == "error":
        print(f"\n\033[31m! {event['text']}\033[0m", file=sys.stderr)
    elif kind == "turn.completed":
        print()
    elif kind == "session.exited":
        print(f"\n\033[2m-- session exited ({event['data'].get('exit_code')}) --\033[0m")


def _print_help() -> None:
    print(
        """adk shell — one shell that drives every coding shell

  adk harness serve [--host H] [--port P]     run the harness daemon
  adk harness ensure [--timeout S] [--json]   start local loopback daemon if down
  adk harness health [--json]                 read-only probe of the daemon (exit 0/2)
  adk harness harnesses [--versions]          what this box can drive (auto-starts loopback daemon)
  adk harness agents                          sovereign agent roster
  adk harness profiles                        model profiles (per-session)
  adk harness list                            live sessions
  adk harness new --harness claude [--model-profile deepseek-flash]
                [--cwd .] [--title T] [--account <slot|alias|email|auto>] [--attach]
  adk harness agy-accounts [summary|status|list|limits|recommend|resolve-route|next|rotate-after-failure|switch]
  adk harness new --harness terminal          a REAL pty terminal
  adk harness new --harness sandbox --target <container>
  adk harness new --harness group --participants aither,atlas
  adk harness send <id> "<text>"
  adk harness attach <id> [--follow]
  adk harness kill <id>
  adk harness parts [--json]                  which parts of the composed harness
                                              are installed here, and what is missing
  adk harness install [--dry-run] [--only X]  install missing composed bricks (uv/pip)
  adk harness up [--status] [--dry-run]       bring up local harness daemons & plugins

Sessions live in the daemon, so one started here is the same session the
browser at aitherium.com attaches to."""
    )
