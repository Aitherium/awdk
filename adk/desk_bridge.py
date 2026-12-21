"""Client for the awdesk bridge (default http://127.0.0.1:47931).

One control plane, many surfaces: the awdesk Fleet/Command windows, ``awsh /fleet``,
``awsh /command``, the Desk MCP tools and these ``adk`` verbs all land on the same
bridge routes, so no two of them can hold a different idea of whether the fleet is
up or what the owner asked for.

Routes (contract shared with awsh and the desk app):

- ``GET  /fleet/status``            -> the fleet verdict (``ok``, ``fleet``, ``held`` ...)
- ``POST /fleet/<verb>``            -> ``down | up | gaming | resume | adopt | open``
- ``POST /command`` ``{"text": ...}`` -> ``200 {id, reply}`` when it finished quickly,
  ``202 {id}`` when the reply lands in history later
- ``GET  /command/history?limit=N`` -> ``{"items": [{id, at, source, text, reply, kind}]}``
- ``GET  /commands``                -> ``{"commands": [{id, label, group}]}`` -- the desk's
  palette rows (snip, record, audio, ink, orb ...), the same names the tray shows
- ``POST /commands/run`` ``{"id", "arg"?}`` -> runs ONE row through the desk's runCommand;
  an id that is not a palette row is refused (404)

Exit codes: 0 ok · 1 refused (the verdict says ``ok: false``) · 2 could not judge (the
bridge is not running and no fallback answered). Silence is never a pass.

Fallback: when the bridge is unreachable for a FLEET verb and ``AWDESK_FLEET_FALLBACK``
names a command (the host's distro-side quiesce script), it is run with the verb's
argv appended and ``--json``; the result says which lane answered (``source``).
"""

from __future__ import annotations

import inspect
import json
import os
import shlex
import subprocess
import time
from pathlib import Path
from typing import Any, Callable, Optional, Tuple

from adk.desk_release import desk_update_hint

#: The port the desk bridge falls back to when nobody persisted a pick.
DEFAULT_BRIDGE_PORT = 47931

#: Where awdesk's launcher persists the port it actually bound
#: (``%APPDATA%\\Desk\\bridge-port.txt``) -- the twin of
#: the platform's own ``desk_bridge.py``, which the fleet side uses.
DESK_PORT_FILE = Path("Desk") / "bridge-port.txt"

FLEET_VERBS = ("status", "down", "up", "gaming", "resume", "adopt", "panel")

#: verb -> (method, path). ``panel`` is the owner-facing name of the bridge's ``open``.
_FLEET_ROUTES = {
    "status": ("GET", "/fleet/status"),
    "down": ("POST", "/fleet/down"),
    "up": ("POST", "/fleet/up"),
    "gaming": ("POST", "/fleet/gaming"),
    "resume": ("POST", "/fleet/resume"),
    "adopt": ("POST", "/fleet/adopt"),
    "panel": ("POST", "/fleet/open"),
}

#: verb -> argv for the fallback script (the distro-side implementation speaks
#: quiesce/resume; ``down``/``up`` are the owner-facing names).
_FALLBACK_ARGV = {
    "status": ["status"],
    "down": ["quiesce", "--all"],
    "up": ["resume"],
    "gaming": ["quiesce", "--deep"],
    "resume": ["resume"],
    "adopt": ["adopt"],
}

#: seconds. ``up`` after ``down`` reloads models one at a time -- minutes, not seconds.
TIMEOUTS = {
    "status": 90.0,
    "adopt": 120.0,
    "gaming": 600.0,
    "down": 900.0,
    "up": 1800.0,
    "resume": 1800.0,
    "panel": 10.0,
    "command": 1800.0,
    "history": 15.0,
    "desktop": 10.0,
    "commands": 15.0,
    "phone": 10.0,
}

Transport = Callable[..., Tuple[int, str]]


def build_request(verb: str) -> Tuple[str, str, Optional[str]]:
    """Pure: fleet verb -> (method, path, body). ``status`` is a GET (the bridge
    answers 405 to a POST there); everything else POSTs with no body."""
    key = verb.lower().strip()
    if key not in _FLEET_ROUTES:
        raise ValueError(f"unknown fleet verb {verb!r} (one of {', '.join(FLEET_VERBS)})")
    method, path = _FLEET_ROUTES[key]
    return (method, path, None)


def build_command_request(text: str) -> Tuple[str, str, str]:
    """Pure: -> ("POST", "/command", json body)."""
    return ("POST", "/command", json.dumps({"text": text}))


def build_history_request(limit: int = 20) -> Tuple[str, str, Optional[str]]:
    """Pure: -> ("GET", "/command/history?limit=N", None)."""
    return ("GET", f"/command/history?limit={int(limit)}", None)


def build_commands_request() -> Tuple[str, str, Optional[str]]:
    """Pure: -> ("GET", "/commands", None) -- the desk's palette rows."""
    return ("GET", "/commands", None)


def build_run_request(command_id: str, arg: Optional[str] = None) -> Tuple[str, str, str]:
    """Pure: palette row id -> ("POST", "/commands/run", body). Refuses an empty id."""
    cid = (command_id or "").strip()
    if not cid:
        raise ValueError("a desk command id is required (see `adk desk commands`)")
    body: dict = {"id": cid}
    if arg is not None:
        body["arg"] = str(arg)
    return ("POST", "/commands/run", json.dumps(body))


DESKTOP_SURFACES = ("overlay", "app", "status")


def build_desktop_request(surface: str) -> Tuple[str, str, Optional[str]]:
    """Pure: desktop surface -> (method, path, body). ``status`` is a GET; ``overlay``
    (the aitherium.com Living Desktop over the Windows desktop) and ``app`` (the full
    AitherDesktop window) POST with no body. No bearer: they raise a window on the
    owner's own screen, the same class as ``fleet panel``."""
    key = (surface or "status").lower().strip()
    if key not in DESKTOP_SURFACES:
        raise ValueError(
            f"unknown desktop surface {surface!r} (one of {', '.join(DESKTOP_SURFACES)})")
    return ("GET" if key == "status" else "POST", f"/desktop/{key}", None)


def build_fallback_argv(verb: str, fallback_cmd: str) -> list[str]:
    """Pure: the fallback command line for a fleet verb. Empty when the verb has no
    fallback (``panel`` needs the desk) or no fallback command is configured."""
    key = verb.lower().strip()
    if not fallback_cmd or key not in _FALLBACK_ARGV:
        return []
    return [*shlex.split(fallback_cmd), *_FALLBACK_ARGV[key], "--json"]


def exit_code_for(status: int, doc: Any) -> int:
    """Pure: HTTP status + verdict -> process exit code (0 ok, 1 refused, 2 cannot judge)."""
    if status in (200, 202):
        if isinstance(doc, dict) and doc.get("cannotJudge"):
            return 2
        if isinstance(doc, dict) and doc.get("ok") is False:
            return 1
        return 0
    if status in (404, 405, 409):
        return 1
    return 2


def bridge_port_file() -> Path:
    """The port file awdesk's launcher writes on THIS machine."""
    appdata = os.environ.get("APPDATA") or os.environ.get("XDG_CONFIG_HOME")
    base = Path(appdata) if appdata else Path.home() / ".config"
    return base / DESK_PORT_FILE


def bridge_port(default: int = DEFAULT_BRIDGE_PORT) -> int:
    """The persisted desk-bridge port, else ``default``. Never raises."""
    try:
        text = bridge_port_file().read_text(encoding="ascii", errors="replace").strip()
        port = int(text)
        return port if 0 < port < 65536 else default
    except (OSError, ValueError):
        return default


def _answers(url: str, timeout: float = 0.3) -> bool:
    """Does a bridge answer ``GET /health`` right now? A closed desk is normal."""
    import urllib.request  # noqa: PLC0415 - only this resolver needs the network

    try:
        with urllib.request.urlopen(url + "/health", timeout=timeout) as resp:  # noqa: S310
            return 200 <= int(getattr(resp, "status", 200) or 0) < 300
    except Exception:  # noqa: BLE001 - refused, timeout and malformed all mean "no"
        return False


_bridge_cache: "tuple[float, str] | None" = None


def _env_bridge_url() -> str:
    """``AWDESK_BRIDGE_URL`` / ``AWDESK_URL``; awsh hands ``AITHERSHELL_AWDESK_URL`` over as the EVENTS url."""
    url = (
        os.environ.get("AWDESK_BRIDGE_URL")
        or os.environ.get("AWDESK_URL")
        or os.environ.get("AITHERSHELL_AWDESK_URL")
        or os.environ.get("AWDESK_PHONE_BASE_URL")
        or ""
    ).strip()
    return url.rstrip("/").removesuffix("/events")


def get_bridge_url(host: str = "127.0.0.1", default: int = DEFAULT_BRIDGE_PORT,
                   *, probe: bool = True) -> str:
    """Where the live desk bridge answers, chosen by LIVENESS.

    Candidates in order: the env URL, the port awdesk's launcher persisted, the
    constant -- the first that answers ``GET /health`` within 300 ms. The FILE is a
    record, not proof: measured 2026-11-07 10:45 PT the running desk (relaunched
    without the Startup launcher) listened on 47931 while the file still said 49031,
    so trusting the file alone fails in the opposite direction. Nothing answering
    means the desk is closed, which is normal; the file's port is then the answer.
    """
    global _bridge_cache
    persisted = f"http://{host}:{bridge_port(default)}"
    if not probe:
        return _env_bridge_url() or persisted
    now = time.monotonic()
    if _bridge_cache is not None and now - _bridge_cache[0] < 30.0:
        return _bridge_cache[1]
    candidates: list[str] = []
    explicit = _env_bridge_url()
    if explicit:
        candidates.append(explicit)
    for port in (bridge_port(default), default):
        url = f"http://{host}:{port}"
        if url not in candidates:
            candidates.append(url)
    chosen = next((url for url in candidates if _answers(url)), persisted)
    _bridge_cache = (now, chosen)
    return chosen


def bridge_token(env: Optional[dict] = None, home: Optional[str] = None) -> str:
    """The bearer the bridge's mutating routes require (POST /fleet/<verb>, POST /command).

    Same resolution as the adk daemon and awsh: ``AITHER_HARNESS_TOKEN``, else
    ``~/.aither/harness_token``. Empty string when neither exists -- the caller then
    sends no header and the bridge answers 401, which ``explain_status`` turns into
    the one-line fix.
    """
    env = os.environ if env is None else env
    from_env = (env.get("AITHER_HARNESS_TOKEN") or "").strip()
    if from_env:
        return from_env
    try:
        path = os.path.join(home or os.path.expanduser("~"), ".aither", "harness_token")
        with open(path, encoding="utf-8") as fh:
            return fh.read().strip()
    except OSError:
        return ""


def explain_status(status: int) -> Optional[str]:
    """Pure: the bridge's auth refusals as a sentence naming the fix, else None."""
    if status == 401:
        return ("desk bridge refused: bearer required -- set AITHER_HARNESS_TOKEN or start "
                "the adk daemon once so ~/.aither/harness_token exists")
    if status == 503:
        return "desk bridge refused: no bridge token configured on the awdesk side (HTTP 503)"
    return None


def _http_transport(
    method: str,
    url: str,
    body: Optional[str],
    timeout: float,
    extra_headers: Optional[dict[str, str]] = None,
) -> Tuple[int, str]:
    """Default transport: (status, text). Raises on connection failure."""
    import httpx  # local import: keeps the pure builders importable without it

    headers = {"content-type": "application/json"} if body is not None else {}
    if method.upper() == "POST":
        token = bridge_token()
        if token:
            headers["authorization"] = f"Bearer {token}"
    if extra_headers:
        headers.update(extra_headers)
    resp = httpx.request(method, url, content=body, headers=headers or None, timeout=timeout)
    return resp.status_code, resp.text


def _parse(text: str) -> Any:
    try:
        return json.loads(text) if text else {}
    except ValueError:
        return {"error": (text or "")[:200]}


class DeskBridgeClient:
    """Talks to the awdesk bridge; falls back to the configured fleet script."""

    def __init__(self, url: Optional[str] = None, transport: Optional[Transport] = None,
                 fallback_cmd: Optional[str] = None,
                 runner: Optional[Callable[[list[str], float], Tuple[int, str]]] = None,
                 sleep: Callable[[float], None] = time.sleep):
        self.url = url or get_bridge_url()
        self.transport = transport or _http_transport
        self.fallback_cmd = (fallback_cmd if fallback_cmd is not None
                             else os.environ.get("AWDESK_FLEET_FALLBACK", ""))
        self.runner = runner or self._run
        self.sleep = sleep

    @staticmethod
    def _run(argv: list[str], timeout: float) -> Tuple[int, str]:
        p = subprocess.run(argv, capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=timeout)
        return p.returncode, p.stdout

    # -- fleet ------------------------------------------------------------------
    def call_fleet(self, verb: str) -> Tuple[int, dict]:
        key = verb.lower().strip()
        method, path, body = build_request(key)
        try:
            status, text = self.transport(method, self.url + path, body, TIMEOUTS.get(key, 60.0))
        except Exception as exc:  # connection refused / timeout: the bridge is not there
            fallback = self._fallback_fleet(key)
            if fallback is not None:
                return fallback
            return (2, {"ok": False, "cannotJudge": True, "source": "none",
                        "error": f"desk bridge unreachable ({exc.__class__.__name__}) "
                                 f"and no AWDESK_FLEET_FALLBACK configured"})
        doc = _parse(text)
        if not isinstance(doc, dict):
            doc = {"ok": False, "error": "non-object verdict"}
        doc["source"] = "bridge"
        refused = explain_status(status)
        if refused and not (status == 503 and doc.get("cannotJudge")):
            doc.update({"ok": False, "cannotJudge": True, "error": refused})
        return (exit_code_for(status, doc), doc)

    def _fallback_fleet(self, key: str) -> Optional[Tuple[int, dict]]:
        argv = build_fallback_argv(key, self.fallback_cmd)
        if not argv:
            return None
        try:
            rc, out = self.runner(argv, TIMEOUTS.get(key, 600.0))
        except Exception as exc:
            return (2, {"ok": False, "cannotJudge": True, "source": "fallback",
                        "error": f"fallback failed: {exc}"})
        start = out.find("{")
        doc = _parse(out[start:]) if start >= 0 else {}
        if not isinstance(doc, dict) or not doc:
            return (2, {"ok": False, "cannotJudge": True, "source": "fallback",
                        "error": f"fallback rc={rc} with no JSON verdict"})
        doc["source"] = "fallback"
        if doc.get("verdict") == "CANNOT_JUDGE":
            doc["cannotJudge"] = True
            return (2, doc)
        return (0 if (rc == 0 and doc.get("ok", True)) else 1, doc)

    # -- command ----------------------------------------------------------------
    def call_command(self, text: str) -> Tuple[int, dict]:
        method, path, body = build_command_request(text)
        try:
            status, raw = self.transport(method, self.url + path, body, TIMEOUTS["command"])
        except Exception as exc:
            return (2, {"ok": False, "cannotJudge": True,
                        "error": f"desk bridge unreachable ({exc.__class__.__name__})"})
        doc = _parse(raw)
        if not isinstance(doc, dict):
            doc = {"error": "non-object reply"}
        refused = explain_status(status)
        if refused:
            doc.update({"ok": False, "cannotJudge": True, "error": refused})
        doc.setdefault("pending", status == 202)
        return (exit_code_for(status, doc), doc)

    # -- palette commands (snip, record, audio, ink, orb ...) ---------------------
    def list_commands(self) -> Tuple[int, list]:
        """(exit, rows). 2 when the bridge is down or answers no list."""
        method, path, body = build_commands_request()
        try:
            status, raw = self.transport(method, self.url + path, body, TIMEOUTS["commands"])
        except Exception:
            return (2, [])
        doc = _parse(raw)
        rows = doc.get("commands") if isinstance(doc, dict) else None
        if status != 200 or not isinstance(rows, list):
            return (2, [])
        return (0, [r for r in rows if isinstance(r, dict)])

    def _send(
        self,
        method: str,
        url: str,
        body: Optional[str],
        timeout: float,
        extra_headers: Optional[dict[str, str]] = None,
    ) -> Tuple[int, str]:
        if not extra_headers:
            return self.transport(method, url, body, timeout)
        try:
            sig = inspect.signature(self.transport)
            params = list(sig.parameters.values())
            has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params)
            has_var_pos = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in params)
            if "extra_headers" in sig.parameters or has_var_kw:
                return self.transport(method, url, body, timeout, extra_headers=extra_headers)
            if "headers" in sig.parameters:
                return self.transport(method, url, body, timeout, headers=extra_headers)
            if has_var_pos or len(params) >= 5:
                return self.transport(method, url, body, timeout, extra_headers)
        except (TypeError, ValueError):
            pass
        return self.transport(method, url, body, timeout)

    def _run_command_http(
        self,
        command_id: str,
        arg: Optional[str] = None,
        *,
        extra_headers: Optional[dict[str, str]] = None,
    ) -> Tuple[int, dict]:
        method, path, body = build_run_request(command_id, arg)
        try:
            status, raw = self._send(
                method, self.url + path, body, TIMEOUTS["commands"], extra_headers=extra_headers
            )
        except Exception as exc:
            return (2, {"ok": False, "cannotJudge": True,
                        "error": f"desk bridge unreachable ({exc.__class__.__name__})"})
        doc = _parse(raw)
        if not isinstance(doc, dict):
            doc = {"error": "non-object reply"}
        if status == 403:
            doc.update({"ok": False, "allowed": False,
                        "error": doc.get("error") or "remote desktop request forbidden by desk bridge"})
            return (1, doc)
        if status == 404:
            doc.update({"ok": False, "error": doc.get("error")
                        or f"no desk command {command_id!r} -- list them with `adk desk commands`"})
            return (1, doc)
        refused = explain_status(status)
        if refused:
            doc.update({"ok": False, "cannotJudge": True, "error": refused})
            return (2, doc)
        doc.setdefault("ok", status == 200)
        return (0 if status == 200 else 2, doc)

    def run_command(self, command_id: str, arg: Optional[str] = None) -> Tuple[int, dict]:
        """Run one palette row. 0 ran · 1 refused (unknown id) · 2 could not judge."""
        return self._run_command_http(command_id, arg)

    def call_remote_command(
        self,
        peer_id: str,
        command_id: str,
        *,
        arg: Optional[str] = None,
        grant_token: str = "",
        policy: Optional[Any] = None,
        gate_path: Optional[Path] = None,
    ) -> Tuple[int, dict]:
        """Enforce fail-closed ``desk_gate.yaml`` before forwarding a remote palette command.

        Evaluates ``evaluate_remote_desk_request`` prior to any HTTP call. When denied,
        returns ``(1, {...})`` without contacting the bridge (with ``requires_card: True``
        when a Decision Card grant is required). When permitted, forwards ``X-A2A-Peer``
        and (when provided) ``X-A2A-Grant`` to ``POST /commands/run``.
        """
        from adk.commands.roster_gate import evaluate_remote_desk_request, load_desk_gate

        peer = (peer_id or "").strip()
        grant = (grant_token or "").strip()
        resolved_policy = (
            policy if policy is not None
            else (load_desk_gate(gate_path) if gate_path is not None else None)
        )
        verdict = evaluate_remote_desk_request(
            peer,
            command_id,
            has_decision_grant=bool(grant),
            policy=resolved_policy,
        )
        if not verdict.get("allowed"):
            reason = verdict.get("reason") or "remote desktop request denied by desk_gate.yaml"
            return (
                1,
                {
                    "ok": False,
                    "allowed": False,
                    "requires_card": bool(verdict.get("requires_card", False)),
                    "peer_id": peer,
                    "command_id": (command_id or "").strip(),
                    "error": reason,
                    "reason": reason,
                },
            )
        extra_headers: dict[str, str] = {"X-A2A-Peer": peer}
        if grant:
            extra_headers["X-A2A-Grant"] = grant
        return self._run_command_http(command_id, arg, extra_headers=extra_headers)

    # -- desktop surfaces -------------------------------------------------------
    def call_desktop(self, surface: str = "status") -> Tuple[int, dict]:
        """Raise the overlay / the AitherDesktop app, or read which are open."""
        method, path, body = build_desktop_request(surface)
        try:
            status, raw = self.transport(method, self.url + path, body, TIMEOUTS["desktop"])
        except Exception as exc:
            return (2, {"ok": False, "cannotJudge": True,
                        "error": f"desk bridge unreachable ({exc.__class__.__name__}) -- "
                                 "the Aither app is not running (desk-start)"})
        doc = _parse(raw)
        if not isinstance(doc, dict):
            doc = {"ok": False, "error": "non-object reply"}
        if status == 404 and "unknown desktop surface" not in str(doc.get("error", "")):
            # A 404 with no verdict body is an awdesk built before the /desktop
            # routes existed -- could-not-judge (2), not a refusal (1).
            return (2, {"ok": False, "cannotJudge": True,
                        "error": "this Aither app is an older build (no /desktop routes) -- "
                                 + desk_update_hint()})
        return (exit_code_for(status, doc), doc)

    def get_history(self, limit: int = 20) -> Tuple[int, list]:
        method, path, body = build_history_request(limit)
        try:
            status, raw = self.transport(method, self.url + path, body, TIMEOUTS["history"])
        except Exception:
            return (2, [])
        doc = _parse(raw)
        items = doc.get("items", []) if isinstance(doc, dict) else []
        return (0 if status == 200 else 2, items)

    def poll_command_reply(self, cmd_id: str, max_wait_s: float = 1800.0,
                           interval_s: float = 2.0) -> Tuple[int, dict]:
        """Poll history until the item carries a reply. Returns (1, ...) on timeout."""
        waited = 0.0
        while True:
            rc, items = self.get_history(50)
            for item in items:
                if item.get("id") == cmd_id and item.get("reply"):
                    return (0, item)
            if waited >= max_wait_s:
                return (1, {"id": cmd_id, "error": f"no reply after {int(max_wait_s)} s"})
            self.sleep(interval_s)
            waited += interval_s

    # -- Virtual Phone Twin (/phone/* on awdesk :47931) -------------------------
    def _phone_call(
        self,
        method: str,
        path: str,
        payload: Optional[dict] = None,
        *,
        timeout: Optional[float] = None,
    ) -> dict:
        """Fail-soft call to ``/phone/*`` on the awdesk loopback bridge."""
        body = json.dumps(payload) if payload is not None else ("{}" if method.upper() == "POST" else None)
        try:
            status, raw = self.transport(
                method.upper(),
                self.url.rstrip("/") + path,
                body,
                TIMEOUTS["phone"] if timeout is None else float(timeout),
            )
        except Exception as exc:
            return {
                "ok": False,
                "status": "offline",
                "error": f"awdesk phone bridge unreachable ({exc.__class__.__name__})",
            }
        doc = _parse(raw)
        if not isinstance(doc, dict):
            doc = {"ok": False, "error": "non-object reply"}
        if 200 <= status < 300:
            doc.setdefault("ok", True)
            return doc
        doc["ok"] = False
        doc.setdefault("httpStatus", int(status))
        doc.setdefault("status", "offline" if status in (404, 502, 503, 504) else "error")
        doc.setdefault("error", f"HTTP {status}")
        return doc

    def phone_status(self) -> dict:
        """GET /phone/status with fail-soft normalized defaults."""
        doc = self._phone_call("GET", "/phone/status")
        if not doc.get("ok"):
            out = {
                "ok": False,
                "status": str(doc.get("status") or "offline"),
                "headline": "Virtual Phone Twin offline",
                "model": "",
                "deviceId": "",
                "transport": "",
                "lanAddrs": [],
                "meshAddr": "",
                "port": 47938,
                "meshListening": False,
                "mirrorState": "stopped",
                "notificationsCount": 0,
                "appsCount": 0,
                "notifications": [],
                "apps": [],
                "pinnedPhones": [],
                "error": str(doc.get("error") or "awdesk offline"),
            }
            out.update({k: v for k, v in doc.items() if v is not None})
            out["ok"] = False
            return out
        net = doc.get("network") if isinstance(doc.get("network"), dict) else {}
        doc.setdefault("status", "ready")
        doc.setdefault("lanAddrs", list(net.get("lanAddrs") or []))
        doc.setdefault("meshAddr", str(net.get("meshAddr") or ""))
        doc.setdefault("port", int(net.get("port") or 47938))
        doc.setdefault("meshListening", bool(net.get("listening")))
        mirror = doc.get("mirror") if isinstance(doc.get("mirror"), dict) else {}
        doc.setdefault("mirrorState", str(mirror.get("state") or "stopped"))
        notifs = doc.get("notifications") if isinstance(doc.get("notifications"), list) else []
        apps = doc.get("apps") if isinstance(doc.get("apps"), list) else []
        doc.setdefault("notificationsCount", len(notifs))
        doc.setdefault("appsCount", len(apps))
        return doc

    def phone_qr(self, *, refresh: bool = False) -> dict:
        """GET /phone/qr (or POST /phone/qr with refresh=True) for zero-account pairing."""
        if refresh:
            doc = self._phone_call("POST", "/phone/qr", {"refresh": True})
        else:
            doc = self._phone_call("GET", "/phone/qr")
        if not doc.get("ok"):
            doc.setdefault("status", "offline")
            doc.setdefault("qrDataUrl", "")
            doc.setdefault("uri", "")
            doc.setdefault("lanAddrs", [])
            doc.setdefault("port", 47938)
            return doc
        doc.setdefault("lanAddrs", [])
        doc.setdefault("port", 47938)
        return doc

    def phone_open(self, *, pkg: str = "", serial: str = "") -> dict:
        """POST /phone/open to raise the native awdesk Virtual Phone Twin window."""
        payload: dict[str, Any] = {}
        if str(pkg or "").strip():
            payload["pkg"] = str(pkg).strip()
        if str(serial or "").strip():
            payload["serial"] = str(serial).strip()
        return self._phone_call("POST", "/phone/open", payload)

    def phone_apps(self, *, refresh: bool = False) -> dict:
        """GET /phone/apps returning synced Android apps."""
        path = "/phone/apps?refresh=1" if refresh else "/phone/apps"
        doc = self._phone_call("GET", path)
        apps = doc.get("apps") if isinstance(doc.get("apps"), list) else []
        doc["apps"] = apps
        doc.setdefault("count", len(apps))
        return doc

    def phone_open_app(self, pkg: str, *, open_panel: bool = True, serial: str = "") -> dict:
        """POST /phone/app/open to launch an Android app inside Virtual Phone Twin."""
        clean_pkg = str(pkg or "").strip()
        if not clean_pkg:
            return {"ok": False, "status": "error", "error": "missing pkg"}
        payload: dict[str, Any] = {"pkg": clean_pkg, "openPanel": bool(open_panel)}
        if str(serial or "").strip():
            payload["serial"] = str(serial).strip()
        return self._phone_call("POST", "/phone/app/open", payload)

    def phone_notifications(self) -> dict:
        """GET /phone/notifications returning active phone notifications."""
        doc = self._phone_call("GET", "/phone/notifications")
        notifs = doc.get("notifications") if isinstance(doc.get("notifications"), list) else []
        doc["notifications"] = notifs
        doc.setdefault("count", len(notifs))
        return doc

    def phone_action(self, action: str, payload: Optional[dict] = None) -> dict:
        """POST /phone/action (mirror-start, mirror-stop, notif-*, clipboard-push, input, ...)."""
        clean_action = str(action or "").strip()
        if not clean_action:
            return {"ok": False, "status": "error", "error": "missing action"}
        body: dict[str, Any] = dict(payload) if isinstance(payload, dict) else {}
        body["action"] = clean_action
        return self._phone_call("POST", "/phone/action", body)

    def phone_pin_desktop(self, pkg: str, label: str = "", icon_b64: str = "") -> dict:
        """POST /phone/pin-desktop to create a native desktop launcher for a phone app."""
        clean_pkg = str(pkg or "").strip()
        if not clean_pkg:
            return {"ok": False, "status": "error", "error": "missing pkg"}
        body: dict[str, Any] = {"pkg": clean_pkg}
        if str(label or "").strip():
            body["label"] = str(label).strip()
        if str(icon_b64 or "").strip():
            body["iconB64"] = str(icon_b64).strip()
        return self._phone_call("POST", "/phone/pin-desktop", body)


DeskBridge = DeskBridgeClient


def phone_status(*, url: Optional[str] = None) -> dict:
    return DeskBridgeClient(url=url).phone_status()


def phone_qr(*, refresh: bool = False, url: Optional[str] = None) -> dict:
    return DeskBridgeClient(url=url).phone_qr(refresh=refresh)


def phone_open(*, pkg: str = "", serial: str = "", url: Optional[str] = None) -> dict:
    return DeskBridgeClient(url=url).phone_open(pkg=pkg, serial=serial)


def phone_apps(*, refresh: bool = False, url: Optional[str] = None) -> dict:
    return DeskBridgeClient(url=url).phone_apps(refresh=refresh)


def phone_open_app(pkg: str, *, open_panel: bool = True, serial: str = "", url: Optional[str] = None) -> dict:
    return DeskBridgeClient(url=url).phone_open_app(pkg, open_panel=open_panel, serial=serial)


def phone_notifications(*, url: Optional[str] = None) -> dict:
    return DeskBridgeClient(url=url).phone_notifications()


def phone_action(action: str, payload: Optional[dict] = None, *, url: Optional[str] = None) -> dict:
    return DeskBridgeClient(url=url).phone_action(action, payload)


def phone_pin_desktop(pkg: str, label: str = "", icon_b64: str = "", *, url: Optional[str] = None) -> dict:
    return DeskBridgeClient(url=url).phone_pin_desktop(pkg, label=label, icon_b64=icon_b64)


__all__ = [
    "FLEET_VERBS", "TIMEOUTS", "DeskBridge", "DeskBridgeClient", "build_request",
    "build_command_request", "build_history_request", "build_fallback_argv",
    "exit_code_for", "get_bridge_url", "bridge_token", "explain_status",
    "build_desktop_request", "DESKTOP_SURFACES",
    "phone_status", "phone_qr", "phone_open", "phone_apps", "phone_open_app",
    "phone_notifications", "phone_action", "phone_pin_desktop",
]
