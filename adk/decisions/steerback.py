"""Get the owner's words back INTO the session that raised the card.

The store always writes the answer to the session's steering mailbox, and that
is the channel that never fails. What it is not, is *immediate*: an interactive
Claude Code tab drains its mailbox on ``UserPromptSubmit``, so a card answered
while the session sits idle reaches the agent only when the owner goes to the
terminal and types something — which is the trip the card was raised to save.

So there are tiers, tried in order, and the caller is told which one landed:

1. **harness PTY** — a session the ``adk harness`` daemon owns is a real pty we
   can write to. This is the strongest form: the text arrives as if typed.
2. **in-flight adk turn** — ``POST /chat/steer`` injects between tool
   iterations of a running turn (``adk.steering``), so a long-running agent
   reacts before its next LLM call.
3. **Antigravity ``agentapi send-message``** — delivers the answer directly into
   a live Antigravity conversation. Note the verified Antigravity API boundary:
   ``product.v1.ConversationService`` exposes only ``CreateConversation``,
   ``ListConversations``, ``GetConversation``, ``UpdateConversation``, and
   ``DeleteConversation`` (no endpoint to resolve a client-only ``ask_question``
   UI modal); ``agentapi send-message`` wakes/steers the conversation cleanly,
   while ``antigravity_hooks.py`` suppresses the duplicate ``ask_question``
   modal when ``awdesk`` is online so the owner only clicks once.
4. **console typing** — Windows-only, opt-in, for an interactive TUI with no
   IPC (see ``adk.decisions.terminal``).

Everything here is best-effort by design and NOTHING here raises. A live tier
that is down must cost the answer nothing, because the mailbox already holds it.
The one thing that is never done is claiming success: the return value
distinguishes "the agent has this now" from "it is queued for whenever the
session next looks", and every surface renders that distinction.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from adk.decisions.store import DecisionCard

#: How long any single live attempt may take. A steer is a nicety layered on top
#: of a mailbox write that already succeeded; it must never hold up a click.
TIMEOUT_SECONDS = float(os.getenv("AITHER_DECISIONS_STEER_TIMEOUT", "3"))

#: An answer whose ``via`` carries one of these is a TEST, never the owner.
#:
#: Measured 2026-11-23: a delivery-path proof answered cards raised by tooling,
#: and the console tier typed "done — check again" into the owner's live
#: terminal, where the session acted on it as a real answer. The mailbox was
#: isolated; the LIVE tiers were not, and a card's ``source.session_pid`` is the
#: owner's process by design. A test-marked answer must therefore never reach a
#: live tier — no harness PTY, no in-flight steer, no console keystrokes, no
#: resume of an ended session. The mailbox write (which the caller isolates) is
#: the whole delivery.
_TEST_VIA_MARKERS = ("(test)", "simulated", "synthetic")


def is_test_answer(via: Any) -> bool:
    """True when an answer's ``via`` marks it as a test/proof, not the owner.

    Convention (set by proof tooling): ``--via "prove (test)"``. Also accepted:
    the words ``simulated``/``synthetic``, and the bare legacy proof marker
    ``prove``.

    A bare ``test`` is deliberately NOT a marker: existing suites answer with
    ``via="test"`` as a neutral caller label and assert the real delivery
    contract, so matching it would change what those tests mean. Proof tooling
    must spell the marker (``prove (test)``).
    """
    text = str(via or "").strip().lower()
    if not text:
        return False
    if text == "prove":
        return True
    return any(marker in text for marker in _TEST_VIA_MARKERS)


def harness_url() -> str:
    explicit = os.getenv("AITHER_HARNESS_URL", "").strip()
    if explicit:
        return explicit.rstrip("/")
    host = os.getenv("AITHER_HARNESS_HOST", "127.0.0.1")
    port = os.getenv("AITHER_HARNESS_PORT", "8362")
    # 127.0.0.1, never localhost: measured on this box, ::1 refuses after
    # 2120 ms while IPv4 connects in 3 ms.
    return f"http://{host}:{port}"


def harness_token() -> str:
    """The daemon bearer, from the environment or the file the daemon writes."""
    token = os.getenv("AITHER_HARNESS_TOKEN", "").strip()
    if token:
        return token
    path = Path.home() / ".aither" / "harness_token"
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _post(url: str, body: dict, token: str = "") -> tuple[bool, str]:
    payload = json.dumps(body).encode("utf-8")
    request = urllib.request.Request(url, data=payload, method="POST")
    request.add_header("Content-Type", "application/json")
    if token:
        request.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
            if 200 <= response.status < 300:
                return True, f"HTTP {response.status}"
            return False, f"HTTP {response.status}"
    except urllib.error.HTTPError as exc:
        return False, f"HTTP {exc.code}"
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return False, f"unreachable: {exc}"


def _get(url: str, token: str = "") -> tuple[bool, str]:
    request = urllib.request.Request(url, method="GET")
    if token:
        request.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
            return 200 <= response.status < 300, f"HTTP {response.status}"
    except urllib.error.HTTPError as exc:
        return False, f"HTTP {exc.code}"
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return False, f"unreachable: {exc}"


def try_harness(session_id: str, text: str) -> tuple[bool, str]:
    """Write into a daemon-owned PTY session. ``(landed, why)``."""
    if not session_id:
        return False, "no session id"
    token = harness_token()
    base = harness_url()
    known, why = _get(f"{base}/sessions/{session_id}", token)
    if not known:
        # A 404 here is the COMMON case (an interactive Claude Code tab is not a
        # daemon session), so it is reported as a miss, never as an error.
        return False, f"not a harness session ({why})"
    ok, detail = _post(f"{base}/sessions/{session_id}/input", {"text": text + "\n"}, token)
    return ok, ("wrote to the harness pty" if ok else f"harness refused ({detail})")


def try_chat_steer(session_id: str, text: str) -> tuple[bool, str]:
    """Inject into an in-flight ``/chat/stream`` turn. ``(landed, why)``."""
    if not session_id:
        return False, "no session id"
    base = os.getenv("AITHER_DECISIONS_STEER_URL", "").strip()
    if not base:
        return False, "no /chat/steer endpoint configured"
    ok, detail = _post(
        f"{base.rstrip('/')}/chat/steer",
        {"session_id": session_id, "message": text, "action": "append"},
    )
    return ok, ("injected into the running turn" if ok else f"steer refused ({detail})")


_SAFE_ANTIGRAVITY_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
_ANTIGRAVITY_OFF = frozenset({"0", "false", "no", "off", "disabled"})
_CREATE_NO_WINDOW = 0x08000000


def _antigravity_session_exists(session_id: str) -> bool:
    """True when ``session_id`` has a recorded Antigravity session JSON file."""
    if not session_id or not _SAFE_ANTIGRAVITY_ID_RE.match(session_id):
        return False
    roots: list[Path] = []
    explicit = os.getenv("AITHER_ANTIGRAVITY_SESSIONS_DIR", "").strip()
    if explicit:
        roots.append(Path(explicit))
    aither_home = os.getenv("AITHER_HOME", "").strip()
    if aither_home:
        roots.append(Path(aither_home) / "antigravity_sessions")
    else:
        roots.append(Path.home() / ".aither" / "antigravity_sessions")
        for users_root in (Path("/mnt/c/Users"), Path("/var/mnt/c/Users")):
            if not users_root.is_dir():
                continue
            try:
                for child in users_root.iterdir():
                    if child.name.lower() in ("public", "default", "default user", "all users"):
                        continue
                    roots.append(child / ".aither" / "antigravity_sessions")
            except OSError:
                continue
    for root in roots:
        try:
            if (root / f"{session_id}.json").is_file():
                return True
        except OSError:
            continue
    return False


def _resolve_agentapi_binary() -> str:
    """Locate the Antigravity ``agentapi`` binary, or ``''`` if unavailable."""
    override = os.getenv("AITHER_ANTIGRAVITY_AGENTAPI", "").strip()
    if override:
        return override if Path(override).is_file() else ""
    found = shutil.which("agentapi")
    if found:
        return found
    default_bin = Path.home() / ".gemini" / "antigravity" / "bin" / "agentapi"
    try:
        if default_bin.is_file():
            return str(default_bin)
    except OSError:
        return ""
    return ""


def try_antigravity(session_id: str, text: str, *, agent: str = "") -> tuple[bool, str]:
    """Deliver ``text`` to an Antigravity conversation via ``agentapi send-message``.

    Returns ``(landed, why)``. Never raises; any miss falls back cleanly to the
    steering mailbox.
    """
    sid = (session_id or "").strip()
    if not sid or not _SAFE_ANTIGRAVITY_ID_RE.match(sid):
        return False, "no valid session id"
    if os.getenv("AITHER_DECISIONS_ANTIGRAVITY_STEER", "1").strip().lower() in _ANTIGRAVITY_OFF:
        return False, "antigravity steer is off"
    is_antigravity = (
        (agent or "").strip().lower() == "antigravity" or _antigravity_session_exists(sid)
    )
    if not is_antigravity:
        return False, "not an antigravity session"
    binary = _resolve_agentapi_binary()
    if not binary:
        return False, "agentapi binary not found"
    extra: dict[str, Any] = {"creationflags": _CREATE_NO_WINDOW} if os.name == "nt" else {}
    try:
        proc = subprocess.run(
            [binary, "send-message", sid, text],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=TIMEOUT_SECONDS,
            check=False,
            **extra,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return False, f"antigravity send-message error ({exc})"
    if proc.returncode == 0:
        return True, "sent via antigravity agentapi send-message"
    detail = (proc.stderr or proc.stdout or "").strip().splitlines()
    hint = f": {detail[0][:120]}" if detail else ""
    return False, f"antigravity send-message failed (rc={proc.returncode}{hint})"


def try_console(session_pid: int, text: str, transcript: str = "") -> tuple[bool, str]:
    """Type into the session's console. Opt-in; see ``adk.decisions.terminal``.

    ``transcript`` lets the terminal tier apply its idle gate: the session must
    have been quiet for a while AND its prompt must be empty before a keystroke
    is written. A session in use is never typed into.
    """
    if not session_pid:
        return False, "no session process recorded"
    try:
        from adk.decisions import terminal
    except ImportError as exc:  # pragma: no cover
        return False, f"terminal module unavailable: {exc}"
    if not terminal.console_input_enabled():
        return False, "console typing is off"
    return terminal.type_into_console(session_pid, text, transcript=transcript)


def deliver(card: DecisionCard, text: str) -> tuple[bool, str]:
    """Best live tier that accepts ``text``. ``(reached_the_agent_now, how)``.

    Returning False is a normal, expected outcome — it means the mailbox is the
    channel and the agent will see this at its next prompt. It is NOT an error,
    and callers must not render it as one; they must also not render it as
    delivery, which is the whole reason this returns a bool instead of None.
    """
    via = getattr(card, "answered_via", "") or ""
    if is_test_answer(via):
        # A test answer must not reach ANY live tier. The console tier is the one
        # that actually did damage (2026-11-23): the card's session_pid is the
        # owner's process, so a keystroke injection lands in whatever prompt they
        # are typing in and the session treats it as them.
        return False, f"test answer (via {via!r}): live tiers skipped, mailbox only"
    session = (card.source.session_id or "").strip()
    attempts: list[str] = []

    landed, why = try_harness(session, text)
    attempts.append(f"harness: {why}")
    if landed:
        return True, why

    landed, why = try_chat_steer(session, text)
    attempts.append(f"chat-steer: {why}")
    if landed:
        return True, why

    landed, why = try_antigravity(session, text, agent=card.source.agent or "")
    attempts.append(f"antigravity: {why}")
    if landed:
        return True, why

    landed, why = try_console(card.source.session_pid, text,
                              transcript=card.source.transcript or "")
    attempts.append(f"console: {why}")
    if landed:
        return True, why

    return False, "; ".join(attempts)


# ── waiters: every agent blocked on a card, and what happens when it closes ────
#
# One card can have several waiters (two agents asked for the same secret, and
# the second JOINED the first one's card). Each is recorded next to the card as
# ``<store>/waiters/<card_id>.json`` -- outside the ``d-*.json`` namespace every
# scan reads, so no listing ever mistakes it for a card. On close, EVERY waiter
# is delivered to: a call still blocking in its tool is left to return the
# answer itself; a live session gets the live tiers (else its mailbox, which a
# live tab drains); a session that is gone gets the answer posted on the card's
# #decisions message and is RESUMED, because a mailbox nobody will ever read is
# not delivery.

WAITERS_DIRNAME = "waiters"


def waiters_file(store: Any, card_id: str) -> Path:
    return Path(store.path) / WAITERS_DIRNAME / f"{card_id}.json"


def _read_waiters(store: Any, card_id: str) -> dict:
    try:
        raw = json.loads(waiters_file(store, card_id).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"waiters": []}
    if not isinstance(raw, dict) or not isinstance(raw.get("waiters"), list):
        return {"waiters": []}
    return raw


def _write_waiters(store: Any, card_id: str, data: dict) -> None:
    target = waiters_file(store, card_id)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, indent=1), encoding="utf-8")
    os.replace(tmp, target)


def load_waiters(store: Any, card_id: str) -> list:
    return [w for w in _read_waiters(store, card_id)["waiters"] if isinstance(w, dict)]


def register_waiter(store: Any, card_id: str, waiter: dict) -> str:
    """Record (or refresh) one waiter on ``card_id``. Returns its key."""
    import time as _time

    key = (str(waiter.get("session_id") or "").strip()
           or f"pid-{int(waiter.get('session_pid') or 0)}-{int(_time.time() * 1000)}")
    with store._lock:  # noqa: SLF001 - same lock as the card it rides on
        data = _read_waiters(store, card_id)
        rows = [w for w in data["waiters"] if isinstance(w, dict) and w.get("key") != key]
        rows.append({**waiter, "key": key, "state": "waiting",
                     "registered_at": _time.time()})
        data["waiters"] = rows
        _write_waiters(store, card_id, data)
    return key


def mark_waiter(store: Any, card_id: str, key: str, state: str) -> None:
    with store._lock:  # noqa: SLF001
        data = _read_waiters(store, card_id)
        for row in data["waiters"]:
            if isinstance(row, dict) and row.get("key") == key:
                row["state"] = state
        _write_waiters(store, card_id, data)


def prompt_pid(store: Any, card_id: str) -> int:
    try:
        return int(_read_waiters(store, card_id).get("prompt_pid") or 0)
    except (TypeError, ValueError):
        return 0


def set_prompt_pid(store: Any, card_id: str, pid: int) -> None:
    with store._lock:  # noqa: SLF001
        data = _read_waiters(store, card_id)
        data["prompt_pid"] = int(pid)
        _write_waiters(store, card_id, data)


def pid_alive(pid: int) -> bool:
    try:
        from adk.decisions import winproc
    except ImportError:  # pragma: no cover
        return False
    try:
        return bool(winproc.pid_alive(int(pid or 0)))
    except (OSError, ValueError):
        return False


def _still_blocking(waiter: dict) -> bool:
    """The waiter's own tool call is still polling and will return the answer."""
    import time as _time

    if waiter.get("state") != "waiting":
        return False
    until = float(waiter.get("waiting_until") or 0)
    return until > _time.time() and pid_alive(int(waiter.get("waiter_pid") or 0))


def session_live(waiter: dict) -> bool:
    """Is anyone there to read a mailbox? A daemon session, or a live process."""
    session = str(waiter.get("session_id") or "").strip()
    if session:
        known, _why = _get(f"{harness_url()}/sessions/{session}", harness_token())
        if known:
            return True
    return pid_alive(int(waiter.get("session_pid") or 0))


def _daemon_post(path: str, body: dict) -> tuple[bool, dict]:
    payload = json.dumps(body).encode("utf-8")
    request = urllib.request.Request(harness_url() + path, data=payload, method="POST")
    request.add_header("Content-Type", "application/json")
    token = harness_token()
    if token:
        request.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            raw = response.read().decode("utf-8", "replace")
            return 200 <= response.status < 300, (json.loads(raw) if raw.strip() else {})
    except urllib.error.HTTPError as exc:
        return False, {"error": f"HTTP {exc.code}"}
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return False, {"error": f"unreachable: {exc}"}


#: How long a spawned/resumed session's title may be. The tab strip shows it
#: whole; a title cut mid-word by the strip is a second thing to decode.
TITLE_MAX = 64


def _continue_title(prefix: str, detail: str) -> str:
    """``prefix`` + the most specific thing the owner can recognise, <= TITLE_MAX.

    Every waiter used to be titled "resumed: credential stored": twelve tabs, no
    one of them naming which continuation it was, so the strip could not be used
    to pick one. The task (or, without one, the session) is what tells them apart.
    """
    text = " ".join(str(detail or "").split())
    if len(prefix) + len(text) <= TITLE_MAX:
        return (prefix + text).strip()
    room = max(1, TITLE_MAX - len(prefix) - 1)
    cut = text[:room]
    # A clipped label stops at a word boundary, never mid-word.
    if " " in cut:
        cut = cut[: cut.rfind(" ")]
    return f"{prefix}{cut.rstrip()}…"


def resume_waiter(waiter: dict, text: str) -> tuple[bool, str]:
    """Bring a dead waiter back: resume its session, else spawn one with its task.

    The same two daemon calls ``awsh_resume`` / ``awsh_spawn`` make, then the
    answer is submitted as the session's next turn so it carries on by itself.
    """
    harness = str(waiter.get("harness") or "claude")
    cwd = str(waiter.get("cwd") or "")
    session = str(waiter.get("session_id") or "").strip()
    task = str(waiter.get("task") or "").strip()
    # The task is what the owner recognises in a tab strip; the session id is
    # the fallback when the waiter recorded no task.
    detail = str(task or session)[:40]
    tried: list[str] = []
    if session:
        ok, out = _daemon_post("/sessions", {
            "harness": harness,
            "resume_session_id": session,
            "cwd": cwd,
            "title": _continue_title("resumed: credential stored — continue ", detail),
        })
        new_id = (out.get("id") or out.get("session_id")) if ok else ""
        if new_id:
            sent, detail_out = _daemon_post(f"/sessions/{new_id}/submit", {"text": text})
            if sent:
                return True, f"resumed {session[:12]} as {new_id}"
            tried.append(f"resume submit refused ({detail_out.get('error', '?')})")
        else:
            tried.append(f"resume refused ({out.get('error', 'no id')})")
    if not task:
        return False, "; ".join(tried + ["no task recorded to spawn from"])
    ok, out = _daemon_post("/sessions", {
        "harness": harness,
        "cwd": cwd,
        "title": _continue_title("credential stored — continue ", detail),
    })
    new_id = (out.get("id") or out.get("session_id")) if ok else ""
    if not new_id:
        return False, "; ".join(tried + [f"spawn refused ({out.get('error', 'no id')})"])
    sent, detail_out = _daemon_post(f"/sessions/{new_id}/submit",
                                    {"text": f"{text}\n\nThe task that needed it: {task}"})
    if sent:
        return True, f"spawned {new_id} to continue the task"
    return False, "; ".join(tried + [f"spawn submit refused ({detail_out.get('error', '?')})"])


def post_to_decisions(store: Any, card: DecisionCard, line: str) -> None:
    """Put the outcome on the card's own #decisions relay message (a fact + sync)."""
    try:
        updated = store.add_facts(card.id, [line[:240]])
    except Exception as exc:  # noqa: BLE001 - delivery must survive the post
        import sys as _sys

        _sys.stderr.write(f"[steerback] could not record on {card.id}: {exc}\n")
        return
    try:
        from adk.decisions.relay_post import sync_card
    except ImportError:  # pragma: no cover
        return
    sync_card(updated or card)


#: Injectable for tests: (waiter, text) -> (ok, why); (store, card, line) -> None.
RESUME_HOOK = resume_waiter
POST_HOOK = post_to_decisions


def waiter_text(card: DecisionCard) -> str:
    from adk.decisions.agent_tools import credential_result

    if (card.kind or "").strip().lower() == "credential":
        res = credential_result(card)
        return (f"Owner answered credential card {card.id}: stored={res['stored']} "
                f"secret={res['secret_name']} scope={res['scope']} "
                f"receipt_digest={res['receipt_digest'] or 'none'}. "
                + ("Read it from the vault (never print it) and continue."
                   if res["stored"] else "It was NOT stored -- do not wait for it."))
    return f"Owner answered decision card {card.id}: {card.answer}"


def deliver_waiters(store: Any, card: DecisionCard) -> list:
    """Deliver ``card``'s outcome to EVERY recorded waiter. Returns one row each."""
    from adk.decisions.store import write_steer

    text = waiter_text(card)
    test_answer = is_test_answer(getattr(card, "answered_via", ""))
    rows: list = []
    waiters = load_waiters(store, card.id)
    source = (card.source.session_id or "").strip()
    if source and source not in {str(w.get("session_id") or "") for w in waiters}:
        # The card was raised elsewhere (the CLI, a hook) and an agent JOINED it:
        # its raiser is a waiter too, and must not lose the delivery it had.
        waiters.append({"key": source, "session_id": source, "state": "waiting",
                        "session_pid": card.source.session_pid,
                        "agent": card.source.agent, "cwd": card.source.cwd})
    for waiter in waiters:
        key = str(waiter.get("key") or "")
        if waiter.get("state") in ("returned", "delivered", "resumed"):
            continue
        if _still_blocking(waiter):
            rows.append({"key": key, "how": "blocking call returns it"})
            continue
        session = str(waiter.get("session_id") or "").strip()
        probe = DecisionCard(id=card.id, title=card.title, source=type(card.source)(
            session_id=session, session_pid=int(waiter.get("session_pid") or 0),
            agent=str(waiter.get("agent") or card.source.agent or "")))
        if test_answer:
            # No live tier for a test answer — not even resuming an ended
            # session, which is a live action too. The mailbox is the only
            # channel a test may use, whatever the waiter's liveness.
            if session:
                write_steer(session, [f"# {text}", ""], suffix="answer",
                            sender="the owner", authority="owner",
                            origin_id=card.id, kind="decision_card")
            mark_waiter(store, card.id, key, "delivered")
            rows.append({"key": key, "how": "mailbox (test answer: no live tier)"})
            continue
        if session_live(waiter):
            landed, how = deliver(probe, text)
            state = "delivered"
            if not landed and session:
                write_steer(session, [f"# {text}", ""], suffix="answer",
                            sender="the owner", authority="owner",
                            origin_id=card.id, kind="decision_card")
                how = "mailbox (session live, drains at its next prompt)"
            elif not landed:
                state, how = "undeliverable", f"live process, no session id ({how})"
            mark_waiter(store, card.id, key, state)
            rows.append({"key": key, "how": how})
            continue
        ok, how = RESUME_HOOK(waiter, text)
        who = waiter.get("agent") or "an agent"
        POST_HOOK(store, card, f"{who} ({session[:12] or 'no session'}) had ended: "
                               + (how if ok else f"resume FAILED: {how}"))
        mark_waiter(store, card.id, key, "resumed" if ok else "resume_failed")
        rows.append({"key": key, "how": how, "resumed": ok})
    return rows


def _self_test() -> int:
    """Prove every tier MISSES cleanly, because missing is the normal case.

    There is deliberately no "it delivered" assertion: that needs a live daemon,
    and a self-test that silently passes when the daemon is absent would assert
    nothing at all. What is asserted is the property that matters — a tier that
    cannot deliver returns False WITH a reason, and never True.
    """
    from adk.decisions.store import DecisionSource

    problems: list[str] = []

    def check(name: str, condition: bool, detail: str = "") -> None:
        print(f"  {'ok  ' if condition else 'FAIL'} {name}{'' if condition else ' ' + detail}")
        if not condition:
            problems.append(name)

    landed, why = try_harness("", "hello")
    check("no session id cannot land on the harness", not landed and bool(why), why)

    # A TEST answer is never a live delivery: the console tier types into the
    # owner's own process, which is how a proof answer became a "real" one
    # (2026-11-23). Both directions are asserted.
    check("a (test) marker IS a test answer", is_test_answer("prove (test)"))
    check("a bare 'test' is a NEUTRAL caller label, not a marker",
          not is_test_answer("test"))
    check("a 'simulated' via IS a test answer", is_test_answer("simulated-run"))
    check("the legacy 'prove' marker IS a test answer", is_test_answer("prove"))
    check("a desk answer is NOT a test answer", not is_test_answer("desk"))
    check("a terminal answer is NOT a test answer", not is_test_answer("terminal"))
    check("an empty via is NOT a test answer", not is_test_answer(""))

    from adk.decisions.store import DecisionCard

    c = DecisionCard(id="d-test", title="t",
                     source=DecisionSource(session_id="s", session_pid=os.getpid()))
    c.answered_via = "prove (test)"
    landed, why = deliver(c, "hello")
    check("deliver() refuses EVERY live tier for a test answer",
          not landed and "live tiers skipped" in why, why)

    landed, why = try_harness("definitely-not-a-session", "hello")
    check("an unknown session is a miss, not a claim", not landed, why)

    previous = os.environ.pop("AITHER_DECISIONS_STEER_URL", None)
    landed, why = try_chat_steer("s", "hello")
    check("chat-steer with no endpoint is a miss", not landed and "configured" in why, why)
    os.environ["AITHER_DECISIONS_STEER_URL"] = "http://127.0.0.1:1"  # nothing listens
    landed, why = try_chat_steer("s", "hello")
    check("chat-steer against a dead port is a miss", not landed, why)
    if previous is None:
        os.environ.pop("AITHER_DECISIONS_STEER_URL", None)
    else:
        os.environ["AITHER_DECISIONS_STEER_URL"] = previous

    landed, why = try_console(0, "hello")
    check("console typing at no pid is a miss", not landed, why)

    card = DecisionCard(id="d-test", title="t",
                        source=DecisionSource(session_id="nope-not-real"))
    landed, why = deliver(card, "hello")
    check("deliver() reports every tier it tried", not landed and why.count(";") >= 1, why)
    check("deliver() never claims a tier it did not use", "harness" in why and "console" in why)

    print()
    if problems:
        print(f"steerback self-test FAILED — {', '.join(problems)}")
        return 1
    print("steerback self-test passed - every tier misses honestly")
    return 0


if __name__ == "__main__":
    raise SystemExit(_self_test())
