"""Durable, cross-process store for decision cards.

Design notes that are consequences of real constraints, not preference:

* **One file per card.** Concurrent Claude Code sessions raise cards at the same
  time. A single shared JSON document would make every raise a read-modify-write
  against a file another session is also rewriting, and the loser's card vanishes
  silently — the exact failure this whole feature exists to prevent. One file per
  card means two raises never touch the same bytes.

* **Atomic replace, never in-place write.** A reader (the daemon, the cockpit, a
  toast) polls this directory constantly. A partially-written file would be read as
  corrupt JSON, and the card would flicker out of the list and back. ``os.replace``
  is atomic on both POSIX and Windows.

* **Durable before visible.** The scratch file is flushed and ``fsync``'d before the
  replace publishes it. Without that, a crash or power loss after the rename but
  before the page cache reached disk left the NAME pointing at NUL bytes: measured
  2026-09-25, ``d-depe.json`` and ``d-pjg7.json`` were 1,466 and 1,545 bytes of
  ``\x00`` and the answers they held were gone.

* **A corrupt card is skipped, never fatal, and never silent.** ``list()`` is called
  by surfaces that must keep working. One unreadable file must not empty the
  cockpit — that would turn "one bad write" into "you have no pending decisions",
  which reads as done. A card that is still unparseable once it is older than
  :data:`CORRUPT_MIN_AGE_SECONDS` is moved to ``corrupt/`` and logged, so it stops
  being re-parsed on every poll and :meth:`DecisionStore.corrupt_cards` reports it.

* **Answering is compare-and-set.** Two surfaces can answer the same card at once
  (you click the toast on the desktop while the phone card is open). The first
  answer wins and the second is told it lost, rather than silently overwriting.

* **The compare-and-set is held by an OS file lock, not a thread lock.** The
  surfaces that race are separate PROCESSES — the daemon serving a Discord
  chat-reply, the ``awask`` CLI that desk spawns, the terminal-reply hook, and
  the producer that raises on every failing pass. A ``threading.RLock`` lives
  inside one interpreter and excludes none of them: measured 2026-09-18, five
  processes answering one card produced 2-4 winners (and each winner ran the
  card's action, so a ``run_now`` spawned the job that many times), and six
  producers raising one deduped card wrote 4-6 card files for a streak that
  must produce exactly one. Every read-modify-write here therefore takes
  :class:`_DirLock` — ``flock`` on POSIX, ``msvcrt.locking`` on Windows — keyed
  on the store DIRECTORY, so two ``DecisionStore`` objects in one process
  exclude each other too. Actions are still applied outside the lock: a lock
  held across a spawn would serialise the owner's reply channel on a scheduled
  job.
"""

from __future__ import annotations

import copy
import json
import logging
import os
import re
import secrets
import socket
import sys
import tempfile
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Iterable, Optional

logger = logging.getLogger("adk.decisions.store")


def scrub_surrogates(value: Any) -> Any:
    """Replace lone UTF-16 surrogates in every string of a JSON-shaped value.

    A terminal reply pasted into a card's answer can carry HALF of an emoji (a
    lone surrogate such as U+DC9D). ``json.dumps`` escapes it on the way to disk
    and ``json.loads`` hands it straight back, but it cannot be encoded as UTF-8,
    so the daemon's FastAPI serializer raised ``PydanticSerializationError`` on
    ANY list containing that card. Measured 2026-09-27: one answered card's
    ``answer_note`` made ``GET /decisions?status=answered`` a 500 for every
    caller, which Genesis surfaced as a 503 on ``/api/v1/decisions``. Scrubbing
    on read heals cards already on disk; scrubbing on write stops new ones.
    """
    if isinstance(value, str):
        if any(0xD800 <= ord(ch) <= 0xDFFF for ch in value):
            return value.encode("utf-8", "replace").decode("utf-8")
        return value
    if isinstance(value, dict):
        return {k: scrub_surrogates(v) for k, v in value.items()}
    if isinstance(value, list):
        return [scrub_surrogates(v) for v in value]
    return value

#: Exactly one of these exists on any platform this runs on. Imported at module
#: level rather than inside the lock so a platform with NEITHER is discovered
#: when the module loads, not on the first contended write.
try:  # POSIX
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None  # type: ignore[assignment]
try:  # Windows
    import msvcrt
except ImportError:  # pragma: no cover - POSIX
    msvcrt = None  # type: ignore[assignment]

STATUS_OPEN = "open"
STATUS_ANSWERED = "answered"
STATUS_EXPIRED = "expired"
STATUS_CANCELLED = "cancelled"

#: Terminal statuses. A card in one of these is never re-answerable.
CLOSED_STATUSES = frozenset({STATUS_ANSWERED, STATUS_EXPIRED, STATUS_CANCELLED})


# -- free text never answers a card ------------------------------------------
#
# Measured 2026-11-16 (d-9vph): the owner typed an angry, unrelated sentence in
# a Claude Code tab and the UserPromptSubmit hook closed a card as its DEFAULT
# ("hold") before any screen had shown it. A reply answers a card only when it
# NAMES an option -- the key or the label -- and this is the ONE rule every
# terminal-reply path (hook, triage T6, ``DecisionStore.answer``) shares.

#: A reply longer than this must also name the card id: a rant that happens to
#: contain the word "keep" is conversation, a short "keep it" is a choice.
REPLY_MAX_WORDS = 6
_REPLY_NOTE_PREFIX = re.compile(r"^terminal reply(?:\s*\([^)]*\))?\s*:\s*", re.I)


def _reply_norm(text: Any) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(text or "").lower()).strip()


def _opt_field(opt: Any, name: str) -> str:
    value = opt.get(name) if isinstance(opt, dict) else getattr(opt, name, "")
    return str(value or "")


def reply_choice(text: Any, options: Iterable[Any], card_id: str = "") -> Optional[str]:
    """The ONE option key a free-text reply names, or None (the card stays OPEN).

    Names = the whole reply IS a key/label; or the reply is short
    (``REPLY_MAX_WORDS``) and contains exactly one option's whole key/label; or
    the reply carries the card id and contains exactly one. Zero or several
    named options -> None. Never the default, never the recommendation.
    """
    said = _reply_norm(_REPLY_NOTE_PREFIX.sub("", str(text or "")))
    if not said:
        return None
    id_named = bool(card_id) and _reply_norm(card_id) in said
    names: dict[str, set[str]] = {}
    for opt in options or ():
        key = _opt_field(opt, "key")
        label = _opt_field(opt, "label")
        for n in (_reply_norm(label), _reply_norm(key)):
            if n:
                names.setdefault(key, set()).add(n)
    exact = sorted(k for k, ns in names.items() if said in ns)
    if len(exact) == 1:
        return exact[0]
    if len(said.split()) > REPLY_MAX_WORDS and not id_named:
        return None
    padded = f" {said} "
    hits = {k: max((n for n in ns if f" {n} " in padded), key=len, default="")
            for k, ns in names.items()}
    hits = {k: n for k, n in hits.items() if n}
    # "keep" inside "keep both": the longer name is the one the reply meant.
    hits = {k: n for k, n in hits.items()
            if not any(n != m and f" {n} " in f" {m} " for m in hits.values())}
    return next(iter(hits)) if len(hits) == 1 else None

URGENCIES = ("low", "normal", "high", "critical")

#: Statuses a dedupe key no longer HOLDS. A card an AGENT cancelled (withdrawn,
#: superseded by grouping, reconciled) or one that expired (nobody answered) did
#: not decide its question, so it must not swallow the next raise of that key.
#: Measured 2026-10-14: a cancelled ``ci-autofix-fail:12801`` would have hidden
#: every later real failure of the same job behind a card nobody can see. A card
#: the OWNER dismissed (``answered_via == CANCEL_VIA_OWNER``) still holds its key,
#: like an answer: a dismissal that re-raised itself on the next pass would be
#: the storm the key exists to stop.
DEDUPE_RELEASED_STATUSES = frozenset({STATUS_CANCELLED, STATUS_EXPIRED})

#: ``answered_via`` of a cancel made on the owner's behalf (desk, card window).
CANCEL_VIA_OWNER = "owner"

#: An ``info`` card is context, not a question ("Nothing to click -- this is
#: context"): left open, it sat in the queue forever and popped like a decision.
#: Owner, 2026-10-07, on an hourly digest still open as "30 of 30". With no
#: deadline of its own, an info card closes after this many seconds. Override:
#: ``AITHER_DECISIONS_INFO_TTL_HOURS``.
INFO_TTL_SECONDS = 6 * 3600

#: A card open longer than this is a STRAGGLER. It is never closed for being old
#: (see :meth:`DecisionStore.sweep`: an unanswered question does not stop
#: mattering), but the queue shows fresh cards before stragglers of the same
#: tier -- measured 2026-10-07: 30 open cards, the oldest 27 days, and the
#: window opened on that one every time. Override: ``AITHER_DECISIONS_STALE_DAYS``.
STALE_AFTER_SECONDS = 7 * 24 * 3600

#: Kinds that mean "a session is stopped until the owner acts". They lead the
#: queue whatever their urgency: a credential ask buried at #28 of 41 behind
#: reports is a session that stays blocked (measured 2026-10-14).
RANK_FIRST_KINDS = ("credential", "blocked")

URGENCY_RANK = {"critical": 0, "high": 1, "normal": 2, "low": 3}

#: A suggested answer that changes nothing. A card carrying one, or carrying a
#: deadline that will apply its own default, is a card nobody is waiting on: it
#: yields to every card that needs the owner, whatever its urgency. Measured
#: 2026-11-10: a 43 h revenue-governor card that keeps "Keep refusing" and streak
#: cards that pick "Keep it scheduled" in 19 h floated over 99+ waiting cards and
#: hid a permission grant a live session was stopped on. MUST equal
#: ``RANK_RULES.noop_labels`` in awdesk's decision-cards.cjs (shared fixture).
NOOP_SUGGESTION_LABELS = ("skip", "keep refusing", "keep it scheduled")

#: The term's value for a self-answering card (0 = needs the owner).
AUTO_DEFAULT_RANK = 1

#: Owner ruling, 2026-11-07: a card nobody can act on any more must stop
#: occupying the queue. An open card whose RAISER session is provably dead and
#: which has no live waiter is retired as ``expired`` after this many hours, with
#: its declared default applied and the reason recorded. Never a silent delete.
#: Override: ``AITHER_DECISIONS_RETIRE_HOURS``.
RETIRE_AFTER_SECONDS = 24 * 3600

#: Kinds that must NEVER auto-retire, however stale or quiet. A credential ask, a
#: blocked session and a security blocker are things the owner still has to see;
#: the whole point of the tier is that it does not go away on its own.
RETIRE_SKIP_KINDS = frozenset({"credential", "blocked", "blocker"})

#: The ``source.agent`` names of a card BOUND TO ONE SESSION'S LIFE. A permission
#: grant asks "may THIS session run this call"; when the session is gone the
#: question cannot be answered into anything -- granting would write an allow
#: rule for a caller that no longer exists, and denying changes nothing. Measured
#: 2026-11-20: the desk tray showed the same ``Allow Claude to use: Bash(...)``
#: card twice, plus "+5 more", for sessions that had ended hours earlier, and one
#: popup announced a grant "waiting 1 h" for a dead session. They are raised as
#: ``kind="blocked"``, which the tier above protects from auto-retirement, so they
#: needed their own rule rather than a shorter TTL.
PERMISSION_GRANT_AGENTS = frozenset({"claude-permission-grant"})

#: How long a card of each kind may sit open once its RAISER is provably gone.
#: The requester of a decision/info card cannot read the answer any more, so the
#: card is history; a blocked/blocker card keeps the longer window because the
#: owner should still see that a session stopped on him. ``credential`` has no
#: TTL: a secret may be wanted by the next session too, so it is never retired on
#: its raiser's death alone. Per-kind overrides are in :func:`kind_ttl_seconds`.
KIND_TTL_SECONDS: dict[str, float] = {
    "info": INFO_TTL_SECONDS,
    "blocked": 12 * 3600,
    "blocker": 24 * 3600,
}


def _env_seconds(name: str, default: float, unit: float) -> float:
    raw = os.getenv(name, "").strip()
    try:
        value = float(raw) * unit if raw else default
    except ValueError:
        return default
    return value if value > 0 else default


def info_ttl_seconds() -> float:
    return _env_seconds("AITHER_DECISIONS_INFO_TTL_HOURS", INFO_TTL_SECONDS, 3600)


def stale_after_seconds() -> float:
    return _env_seconds("AITHER_DECISIONS_STALE_DAYS", STALE_AFTER_SECONDS, 86400)


def retire_after_seconds() -> float:
    """How long a dead-session card may sit open before the store retires it."""
    return _env_seconds("AITHER_DECISIONS_RETIRE_HOURS", RETIRE_AFTER_SECONDS, 3600)


def unbound_grant_ttl_seconds() -> float:
    """How long a permission grant that names NO session survives.

    Legacy cards: before 2026-11-20 the raise carried no session id and no pid
    (measured on the owner's store that day: four ``Allow Claude to use: ...``
    cards, 20-22 h old, ``session_id=""`` and ``session_pid=0``), so positive
    proof of death is impossible for them. A grant that names no session can
    also never be answered into anything meaningful -- granting writes a
    standing allow rule for an UNKNOWN caller -- so it retires on its KIND's
    window (the blocked TTL, 12 h), not at once and not never. Override:
    ``AITHER_DECISIONS_UNBOUND_GRANT_TTL_HOURS``.
    """
    return _env_seconds("AITHER_DECISIONS_UNBOUND_GRANT_TTL_HOURS",
                        kind_ttl_seconds("blocked") or RETIRE_AFTER_SECONDS,
                        3600)


def kind_ttl_seconds(kind: str) -> Optional[float]:
    """How long a card OF THIS KIND survives its requester being provably gone.

    ``None`` means "never retire on the death of its raiser" (credential asks:
    the secret outlives the session that first wanted it). Env overrides:
    ``AITHER_DECISIONS_INFO_TTL_HOURS``, ``AITHER_DECISIONS_BLOCKED_TTL_HOURS``,
    ``AITHER_DECISIONS_RETIRE_HOURS`` (every other kind).
    """
    k = (kind or "decision").strip().lower()
    if k == "credential":
        return None
    if k == "info":
        return info_ttl_seconds()
    if k in ("blocked", "blocker"):
        default = KIND_TTL_SECONDS.get(k, 12 * 3600)
        return _env_seconds("AITHER_DECISIONS_BLOCKED_TTL_HOURS", default, 3600)
    return retire_after_seconds()


def _source_field(card: Any, name: str) -> Any:
    """One field from the card's ``source`` (a ``DecisionSource`` or a dict)."""
    src = _field(card, "source")
    if src is None:
        return None
    if isinstance(src, dict):
        return src.get(name)
    return getattr(src, name, None)


def is_permission_grant(card: Any) -> bool:
    """A card that asked permission for ONE session's call (``claude-permission-grant``).

    Identified by the raising agent the tool records in ``raised_by``; a card
    whose ``kind`` says so is accepted too, so a future raiser cannot be missed
    by spelling.
    """
    agent = str(_source_field(card, "agent") or "").strip().lower()
    kind = str(_field(card, "kind") or "").strip().lower()
    return agent in PERMISSION_GRANT_AGENTS or kind in PERMISSION_GRANT_AGENTS


def is_actionable(card: Any, *, directory: Optional[Path] = None) -> bool:
    """Can anyone still act on this card? False only on POSITIVE proof they cannot.

    The one case that needs no waiting: a permission grant whose requester is
    provably gone. Granting it would write an allow rule for a session that no
    longer exists, and denying it changes nothing, so no surface should count or
    show it -- even during the seconds before the retirement sweep closes it.
    Everything else stays actionable here: a credential ask, and any card whose
    requester cannot be measured, must never be hidden.
    """
    if not is_permission_grant(card):
        return True
    if str(_field(card, "kind") or "").strip().lower() == "credential":
        return True
    try:
        from adk.decisions import liveness
    except ImportError:  # pragma: no cover - packaging accident
        return True
    return not liveness.raiser_gone(card, directory=directory)


def is_straggler(card: "DecisionCard", now: Optional[float] = None) -> bool:
    """Open, and older than the staleness line."""
    t = time.time() if now is None else now
    return card.is_open and (t - card.created_at) > stale_after_seconds()


def _field(card: Any, name: str) -> Any:
    """One field from a ``DecisionCard`` OR its ``to_dict()`` shape (tests pass both)."""
    if isinstance(card, dict):
        return card.get(name)
    return getattr(card, name, None)


def suggested_label(card: Any) -> str:
    """The label of the option the card suggests (``default_key``), else ``""``."""
    key = str(_field(card, "default_key") or "").strip().lower()
    if not key:
        return ""
    for opt in _field(card, "options") or []:
        opt_key = str(_field(opt, "key") or "").strip().lower()
        if opt_key == key:
            return str(_field(opt, "label") or _field(opt, "key") or "")
    return ""


def is_noop_suggestion(card: Any) -> bool:
    """The suggested answer changes nothing: "Skip", "Keep refusing", "Keep it scheduled"."""
    label = suggested_label(card).strip().lower()
    if not label:
        return False
    for noop in NOOP_SUGGESTION_LABELS:
        if not label.startswith(noop):
            continue
        rest = label[len(noop):len(noop) + 1]
        if not rest or not rest.isalnum():
            return True
    return False


def has_auto_default(card: Any) -> bool:
    """A future-proof self-answer: a deadline that applies the declared default."""
    return (float(_field(card, "deadline") or 0) > 0
            and bool(str(_field(card, "default_key") or "").strip()))


def is_self_answering(card: Any) -> bool:
    """Nobody is waiting on the owner: the card will answer itself, or its answer is a no-op."""
    return has_auto_default(card) or is_noop_suggestion(card)


def rank_key(card: "DecisionCard", now: Optional[float] = None) -> tuple:
    """The sort key of :func:`rank`, exposed so a test can name which term decided.

    1. credential / blocked first (a session is stopped on it);
    2. a card that ANSWERS ITSELF (a deadline applies its declared default) or
       whose suggestion is a no-op ("Skip") yields to every card needing a human
       -- whatever its urgency (measured 2026-11-10);
    3. urgency, critical first (an unknown urgency ranks as normal);
    4. fresh before straggler (open past :func:`stale_after_seconds`);
    5. age, oldest first -- the longest-blocking card of a tier leads;
    6. id, so equal cards order the same way on every surface.
    """
    t = time.time() if now is None else now
    kind = (_field(card, "kind") or "").strip().lower()
    return (
        0 if kind in RANK_FIRST_KINDS else 1,
        AUTO_DEFAULT_RANK if is_self_answering(card) else 0,
        URGENCY_RANK.get((_field(card, "urgency") or "").strip().lower(), 2),
        1 if is_straggler(card, t) else 0,
        float(_field(card, "created_at") or 0.0),
        _field(card, "id") or "",
    )


def rank(cards: "Iterable[DecisionCard]", now: Optional[float] = None) -> "list[DecisionCard]":
    """THE queue order. Every surface that shows "what is waiting" in order uses
    this (the card window, ``list(order="queue")``, the daemon's ``?order=queue``)
    and the desk reads the same cases from ``card_rank_cases.json``, so two
    surfaces can never disagree about which card is first. Nothing is dropped."""
    t = time.time() if now is None else now
    return sorted(cards, key=lambda c: rank_key(c, t))


def queue_order(cards: "Iterable[DecisionCard]",
                now: Optional[float] = None) -> "list[DecisionCard]":
    """The order the INTERRUPTING window walks. Kept as a name for its callers;
    it is :func:`rank`, so the window and every other surface agree."""
    return rank(cards, now)


def surface_order(cards: "Iterable[DecisionCard]",
                  now: Optional[float] = None) -> "list[DecisionCard]":
    """What to act on NOW — the order the ONE-CARD surfaces walk.

    Owner, 2026-11-20, on an inbox of 58: "the newest high-urgency card is
    always the one surfaced". :func:`rank` answers "what has waited longest" and
    is right for a LIST; a surface that shows ONE card must lead with the ask
    that needs him in this minute, so this delegates to :func:`adk.decisions.beam.ask_rank`
    -- needs-you kinds first, then urgency, then NEWEST first -- and the desk
    (``decision-cards.cjs`` ``surfaceCards``) implements the same key. There is
    no second ranking rule here; the beam is the engine and this is the name a
    store caller reaches for.
    """
    from adk.decisions import beam

    t = time.time() if now is None else now
    return sorted(cards, key=lambda c: beam.ask_rank(c, t))


def credential_dedupe_key(card: "DecisionCard") -> str:
    """``cred:<recipe or secret_name>:<scope>`` -- the identity of a credential ASK.

    Two sessions asking for the same secret family must reach the owner as ONE
    card (measured 2026-10-14: three open Proton Bridge cards for one login).
    The recipe names the family when there is one (``AITHER_IMAP_PASS`` and
    ``proton_bridge_pw_x`` are both the ``proton_bridge`` recipe); otherwise the
    vault key does. Characters outside the dedupe-key alphabet become ``-``.
    """
    family = (card.credential_recipe or card.secret_name or "").strip()
    if not family:
        return ""
    scope = (card.credential_scope or "platform").strip() or "platform"
    return re.sub(r"[^A-Za-z0-9:._@+-]", "-", f"cred:{family}:{scope}")[:160]

#: Card ids are typed by humans ("adk decide answer d-7f3a 2"), so they are short
#: and use an unambiguous alphabet — no 0/o/1/l.
_ID_ALPHABET = "23456789abcdefghjkmnpqrstuvwxyz"
_ID_RE = re.compile(r"^d-[" + _ID_ALPHABET + r"]{4,12}$")

#: directory -> {file name -> (mtime_ns, size, parsed raw dict)}. The daemon serves
#: ``/decisions`` to every desk surface on a poll, and ``list()`` used to read and
#: JSON-parse every card file (~1400 on the owner's box) per call -- the daemon's
#: second-largest idle CPU cost (measured 2026-09-27). A file is re-read only when
#: its (mtime, size) changed; ``os.scandir`` supplies both from the directory
#: listing itself on Windows, so an unchanged directory costs one enumeration.
_RAW_CACHE: dict[str, dict[str, tuple[int, int, dict[str, Any]]]] = {}
_RAW_CACHE_LOCK = threading.Lock()

#: A dedupe key is a producer-chosen identity for the QUESTION, not for the card
#: ("this job, this failure streak"). It is compared, never joined onto a path,
#: but it is written by an automated producer on every pass, so its shape is
#: pinned here rather than trusted: an unbounded key would be an unbounded scan.
_DEDUPE_RE = re.compile(r"^[A-Za-z0-9:._@+-]{1,160}$")

#: The id grammar of a universe object: ``platform`` or ``<kind>:<rest>``
#: (``svc:Secrets``, ``secret:STRIPE_API_KEY``, ``repo:owner/name``).
_SUBJECT_RE = re.compile(r"^(platform|[a-z]+:[A-Za-z0-9._/@:-]{1,160})$")


def normalize_subject(value: Any) -> str:
    """``value`` when it is a well-formed universe object id, else ``""``.

    The subject is THE UNIVERSE OBJECT THIS CARD CONCERNS -- a service, a node, a
    secret, a session -- so a surface can draw the card on that object. It is
    unrelated to the dedupe "same subject" prefix (:meth:`DecisionStore._dedupe_prefix`),
    which is the identity of the QUESTION and never reads this field.
    """
    if not isinstance(value, str):
        return ""
    text = value.strip()
    return text if _SUBJECT_RE.match(text) else ""


class DecisionError(RuntimeError):
    """A card operation that could not be completed as asked."""


class CancelNoteRequiredError(DecisionError, ValueError):
    """A card was withdrawn by someone other than the session that raised it, with
    no reason. Both a ``DecisionError`` (every surface already reports those) and
    a ``ValueError`` (it is a bad argument, not a store failure)."""


class StaleCardUIError(DecisionError):
    """``set_ui`` lost the compare-and-set: the card's text moved since compile."""


class CardClosedError(DecisionError):
    """A write that only an OPEN card accepts reached a closed one."""


#: Sub-directory of the store that unparseable cards are moved into. Not ``d-*.json``
#: at the top level, so no listing, glob or dedupe scan sees them again.
CORRUPT_DIRNAME = "corrupt"

#: A card file must have been unparseable for at least this long before it is
#: quarantined. Every writer here publishes through an atomic replace, so a young
#: unparseable file is only ever a foreign, non-atomic writer mid-write; the grace
#: window keeps that writer's file from being moved out from under it.
CORRUPT_MIN_AGE_SECONDS = 60.0

#: Scratch ``*.tmp`` files older than this are a writer that died between write
#: and replace. Nothing will ever publish them, so :meth:`DecisionStore.sweep`
#: removes them.
STALE_TMP_SECONDS = 3600.0


def _durable_write_text(path: Path, text: str) -> None:
    """Write ``text`` to ``path`` and force it to disk before returning.

    The caller publishes ``path`` with ``os.replace``; the fsync is what makes the
    bytes, not just the name, survive a crash. Same newline translation as
    ``Path.write_text`` so the on-disk format does not change.
    """
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)
        fh.flush()
        os.fsync(fh.fileno())


# ── cross-process exclusion ───────────────────────────────────────────────────

#: How long a read-modify-write waits for the directory lock before refusing.
#: Every holder releases inside one file write, so reaching this means a holder
#: died wedged rather than that the store is busy — and a refusal the caller can
#: print beats a surface that blocks forever on the owner's reply channel.
LOCK_TIMEOUT_SECONDS = 20.0

#: Name of the lock file inside the card directory. It is NOT ``d-*.json``, so
#: no listing, glob or dedupe scan ever sees it.
LOCK_FILENAME = ".decisions.lock"


class _DirLock:
    """One exclusive lock per decisions DIRECTORY, across threads and processes.

    Reentrant, because the store's own methods nest (``answer`` -> ``get``, and
    ``_expire_if_due`` -> ``get`` -> ``_read_file``): an inner ``with`` must not
    deadlock on the outer one. The reentrancy is per *lock object*, and there is
    exactly one lock object per directory in this interpreter (see
    :func:`_dir_lock`), so two ``DecisionStore`` instances pointed at one
    directory share it rather than each minting a private lock that excludes
    nobody.

    The OS primitive differs by platform and neither is advisory-for-show:
    ``flock`` on POSIX is held by the open file DESCRIPTION, so a second
    ``open()`` in the same process still blocks; Windows byte-range locks are
    held by the HANDLE, with the same consequence.
    """

    def __init__(self, path: Path) -> None:
        self._path = Path(path)
        self._rlock = threading.RLock()
        self._depth = 0
        self._handle: Any = None

    def __enter__(self) -> "_DirLock":
        self._rlock.acquire()
        self._depth += 1
        if self._depth == 1:
            try:
                self._acquire()
            except BaseException:
                # Never leave the thread lock held by a failed acquire: the next
                # caller in this process would block forever on a lock nobody owns.
                self._depth -= 1
                self._rlock.release()
                raise
        return self

    def __exit__(self, *_exc: Any) -> bool:
        if self._depth == 1:
            self._release()
        self._depth -= 1
        self._rlock.release()
        return False

    def _acquire(self) -> None:
        if fcntl is None and msvcrt is None:  # pragma: no cover - no such platform
            raise DecisionError(
                "this platform offers neither fcntl nor msvcrt, so the card store "
                "cannot be made safe against a second process — refusing rather "
                "than pretending the compare-and-set holds")
        deadline = time.monotonic() + LOCK_TIMEOUT_SECONDS
        handle = None
        try:
            self._path.mkdir(parents=True, exist_ok=True)
            # "a+b": created if absent, never truncated, and opening it takes no
            # lock — the lock is the explicit call below.
            handle = open(self._path / LOCK_FILENAME, "a+b")
            while True:
                try:
                    if fcntl is not None:
                        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    else:
                        handle.seek(0)
                        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                except OSError:
                    if time.monotonic() >= deadline:
                        raise DecisionError(
                            f"could not take the card-store lock on {self._path} "
                            f"within {LOCK_TIMEOUT_SECONDS:g}s; another process is "
                            "holding it") from None
                    # Short sleep, not a spin: a contended raise is measured in
                    # milliseconds and a busy loop would starve the holder.
                    time.sleep(0.005)
                    continue
                self._handle = handle
                return
        except BaseException:
            if handle is not None:
                handle.close()
            raise

    def _release(self) -> None:
        handle, self._handle = self._handle, None
        if handle is None:
            return
        try:
            if fcntl is not None:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            else:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        except OSError as exc:
            # Closing the handle drops the lock on both platforms, so a failed
            # unlock is not a leak — but it is not nothing either: it means the
            # OS disagreed with us about what we held, and the next contended
            # write is where that shows up. Said once, on stderr, rather than
            # swallowed, and never re-raised: this runs in `finally`-shaped
            # unwinding and must not mask the caller's own exception.
            print(f"[decisions] lock release on {self._path} refused: "
                  f"{exc.__class__.__name__}: {exc}", file=sys.stderr)
        finally:
            handle.close()


_DIR_LOCKS: dict[str, _DirLock] = {}
_DIR_LOCKS_GUARD = threading.Lock()


def _dir_lock(path: Path) -> _DirLock:
    """THE lock object for this directory in this interpreter."""
    try:
        resolved = Path(path).resolve()
    except OSError:  # pragma: no cover - unresolvable path
        resolved = Path(path)
    # Windows paths are case-insensitive, so two spellings of one directory must
    # not mint two locks that exclude nobody.
    key = str(resolved).lower() if os.name == "nt" else str(resolved)
    with _DIR_LOCKS_GUARD:
        lock = _DIR_LOCKS.get(key)
        if lock is None:
            lock = _DirLock(resolved)
            _DIR_LOCKS[key] = lock
        return lock


_TEST_DECISIONS_DIR: Path | None = None


def _under_pytest() -> bool:
    return bool(os.getenv("PYTEST_CURRENT_TEST")) or "pytest" in sys.modules


def decisions_dir() -> Path:
    """The card directory, honouring ``AITHER_DECISIONS_DIR`` for tests and tenants.

    Under pytest with no explicit dir, a per-process TEMP store -- never the owner's.
    Measured 2026-09-24: one night of test runs (expedition-gate tests in a worktree,
    the card-plane suites) raised 322 cards into ~/.aither/decisions, doubling the
    owner's inbox to 608 and feeding the popups that interrupt games.
    """
    global _TEST_DECISIONS_DIR
    env = os.getenv("AITHER_DECISIONS_DIR", "").strip()
    if env:
        base = Path(env)
    elif _under_pytest():
        if _TEST_DECISIONS_DIR is None:
            _TEST_DECISIONS_DIR = Path(tempfile.mkdtemp(prefix="aither-decisions-test-"))
        base = _TEST_DECISIONS_DIR
    else:
        base = Path.home() / ".aither" / "decisions"
    base.mkdir(parents=True, exist_ok=True)
    return base


_TEST_STEER_DIR: Path | None = None


def steer_dir() -> Path:
    """Root of the steering mailbox the answer round-trip writes into.

    This is the path ``COCKPIT-DESIGN.md`` specifies and the UserPromptSubmit hook
    drains. Keeping the two in one place stops them drifting apart.

    Under pytest with no explicit dir, a per-process TEMP mailbox -- the same seam
    :func:`decisions_dir` has. Without it a test that answered a card wrote a steer
    file into the owner's real ``~/.aither/steer``, where nothing drains a test
    session's box and the files accumulate forever.
    """
    global _TEST_STEER_DIR
    env = os.getenv("AITHER_STEER_DIR", "").strip()
    if env:
        base = Path(env)
    elif _under_pytest():
        if _TEST_STEER_DIR is None:
            _TEST_STEER_DIR = Path(tempfile.mkdtemp(prefix="aither-steer-test-"))
        base = _TEST_STEER_DIR
    else:
        base = Path.home() / ".aither" / "steer"
    base.mkdir(parents=True, exist_ok=True)
    return base


# ── the steering mailbox writer ───────────────────────────────────────────────
#
# The mailbox is a DIRECTORY OF MARKDOWN FILES, and nothing about it requires a
# DecisionCard — only today's signature did. Everything that wants to put text in
# front of a running Claude Code tab (an answered card, a peer agent's request, an
# `awsh` send that found no managed pty) writes through :func:`write_steer`, so
# there is exactly one place that decides a filename, an atomicity strategy and
# an AUTHORITY stamp.

#: The two authorities that exist, most-authoritative first. The drain hook builds
#: a DIFFERENT preamble per file from this value: an ``owner`` file is injected as
#: an instruction from the person, a ``peer`` file as a request from another agent
#: that carries no authority and must be judged on its merits. Getting this wrong
#: in the peer direction hands a stranger the owner's voice, so an unrecognised
#: value is coerced to the LEAST authority rather than refused — a dropped steer
#: is recoverable, a promoted one is not.
STEER_AUTHORITIES = ("owner", "peer")

#: A session id becomes a DIRECTORY NAME under :func:`steer_dir`, so its shape is
#: validated rather than trusted — a caller-supplied id must not walk out of the
#: mailbox. Deliberately the same expression the drain hook validates with; a
#: write this accepts and the hook rejects would sit unread forever.
_STEER_SESSION_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")

#: An origin id becomes part of a FILENAME. Unlike the session id it is folded
#: rather than refused: a peer's event id is not ours to shape, and refusing the
#: write would lose the steer to make a cosmetic point about a filename.
_STEER_ID_UNSAFE = re.compile(r"[^A-Za-z0-9._-]+")


#: The magic token a reader keys on to recognise line 1 as a steer header at
#: all. Neutralised out of every caller-supplied attribute value below — not
#: because it can re-open the comment (the quote and ``-->`` guards already
#: stop that), but because it lets forged text simply BE the token a careless
#: reader might grep for (``"aither-steer v1" in text``) rather than parse
#: with the anchored regex. Case-folded: a reader that lowercases first must
#: not be foolable by a differently-cased copy.
_STEER_TOKEN_RE = re.compile(re.escape("aither-steer"), re.IGNORECASE)


def _steer_attr(value: object) -> str:
    """One header attribute value, made safe to sit inside an HTML comment.

    🚩 Trap: these values are caller-supplied text, and the header is the ONLY
    thing downstream has to tell an owner file from a peer's. A ``"`` would end
    the attribute early and a ``-->`` would end the comment, either of which lets
    a sender continue in raw markup and forge ``authority="owner"`` on what looks
    like line 1. Both are neutralised here, at the single place that writes a
    header, rather than in each caller — plus the token itself, so a forged
    value cannot even spell ``aither-steer v1`` a second time on the line.
    """
    text = "" if value is None else str(value)
    text = " ".join(text.replace('"', "'").split())
    while "-->" in text:  # shrinks every pass, so this terminates
        text = text.replace("-->", "->")
    text = _STEER_TOKEN_RE.sub("aither_steer", text)
    return text[:200]


def write_steer(
    session_id: str,
    lines: Iterable[str],
    *,
    suffix: str,
    sender: str,
    authority: str = "peer",
    origin_id: str = "",
    kind: str = "",
) -> Optional[Path]:
    """Atomically drop one markdown file into a session's steering mailbox.

    Returns the file written, or ``None`` when ``session_id`` is missing or
    malformed (nothing is created in that case — not a partial file, not the
    session directory).

    ``authority`` must be one of :data:`STEER_AUTHORITIES`; anything else becomes
    ``"peer"``. It defaults to ``"peer"`` so a caller added later that forgets the
    argument under-claims instead of over-claiming.

    ``kind`` is a free-form classification of who sent this, stamped verbatim for
    the reader (the dispatcher stamps the target kind it resolved, e.g.
    ``claude_code``). Nothing keys behaviour on it today — ``authority`` and
    ``from`` are the parsed fields — so it is descriptive, not load-bearing.
    """
    if not session_id or not _STEER_SESSION_RE.match(session_id):
        return None
    # 🚩 Trap: the charset alone (`[A-Za-z0-9._-]`) admits a bare "." or "..",
    # which is a NAME the regex accepts but a directory the filesystem
    # interprets specially — `steer_dir() / ".."` is the mailbox's own PARENT.
    # A charset check is not a path check; a dot-segment is refused explicitly.
    if session_id in (".", ".."):
        return None
    if authority not in STEER_AUTHORITIES:
        authority = "peer"

    box = steer_dir() / session_id
    box.mkdir(parents=True, exist_ok=True)

    stamp = time.strftime("%Y%m%dT%H%M%S", time.gmtime())
    origin = _STEER_ID_UNSAFE.sub("-", str(origin_id or ""))[:64].strip("-")
    # An empty origin would leave a "--" in the middle of every name, so the
    # segment is omitted rather than rendered blank. Card writes always carry
    # one, which is why today's card filenames are unchanged.
    base = "-".join(part for part in (stamp, origin, suffix) if part)
    target = box / f"{base}.md"
    # A burst of steers inside one second must not overwrite each other.
    counter = 1
    while target.exists():
        target = box / f"{base}-{counter}.md"
        counter += 1

    header = (
        f'<!-- aither-steer v1 authority="{authority}" from="{_steer_attr(sender)}" '
        f'kind="{_steer_attr(kind)}" event="{_steer_attr(origin_id)}" -->'
    )
    body = "\n".join([header, *lines])
    # The reader polls this directory with a `*.md` glob, so the in-progress file
    # must not END in `.md` — appending `.tmp` keeps it invisible until the
    # replace publishes it whole. The pid keeps two processes racing on the same
    # second from sharing one scratch file and truncating each other's bytes.
    tmp = box / f"{target.name}.{os.getpid()}.tmp"
    _durable_write_text(tmp, body)
    os.replace(tmp, target)
    return target


def _new_id() -> str:
    return "d-" + "".join(secrets.choice(_ID_ALPHABET) for _ in range(4))


@dataclass
class DecisionOption:
    """One thing the owner can choose.

    ``consequence`` is separate from ``label`` on purpose: a label answers "what is
    this called", a consequence answers "what happens to my machine if I pick it",
    and only the second one lets somebody decide from a phone lock screen.
    """

    key: str
    label: str
    consequence: str = ""
    recommended: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "DecisionOption":
        return cls(
            key=str(raw.get("key") or "").strip(),
            label=str(raw.get("label") or "").strip(),
            consequence=str(raw.get("consequence") or "").strip(),
            recommended=bool(raw.get("recommended")),
        )


@dataclass
class DecisionSource:
    """Where the card came from — enough to walk back to the blocked session."""

    session_id: str = ""
    agent: str = ""
    cwd: str = ""
    branch: str = ""
    host: str = field(default_factory=socket.gethostname)
    pid: int = field(default_factory=os.getpid)
    #: The LONG-LIVED process that owns the terminal tab — not ``pid``.
    #: ``pid`` is whoever ran ``adk decide ask``, which for a hook-raised card is
    #: a detached helper that exits in milliseconds; walking up from a dead pid
    #: finds nothing, so the terminal could never be located later. This is
    #: resolved at RAISE time and is what the card's terminal controls act on.
    session_pid: int = 0
    #: Where a live steer can be delivered: "harness" (a daemon PTY session),
    #: "adk" (an in-flight /chat/stream turn) or "" (mailbox only).
    steer_channel: str = ""
    #: The session transcript, so the card's context is EXPLORABLE rather than
    #: merely asserted. An anchor, not a snapshot: the panel harvests at click
    #: time (adk.decisions.context), because a snapshot taxes every raise and is
    #: stale by the time anybody reads it.
    transcript: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "DecisionSource":
        return cls(
            session_id=str(raw.get("session_id") or ""),
            agent=str(raw.get("agent") or ""),
            cwd=str(raw.get("cwd") or ""),
            branch=str(raw.get("branch") or ""),
            host=str(raw.get("host") or ""),
            pid=int(raw.get("pid") or 0),
            session_pid=int(raw.get("session_pid") or 0),
            steer_channel=str(raw.get("steer_channel") or ""),
            transcript=str(raw.get("transcript") or ""),
        )


@dataclass
class DecisionNote:
    """A free-text steer the owner typed at the card, without answering it.

    This exists because an option list is a closed question, and the owner's
    answer is very often "none of those — do this instead". Before notes, that
    answer had nowhere to go: the only control on the card was a button, so the
    owner had to walk to the terminal and type there, which is the exact journey
    the card was supposed to remove.

    A note does NOT close the card. Steering and deciding are different acts:
    "also check the staging box" is guidance, not a verdict, and swallowing the
    card on the first typed sentence would lose the decision it was raised for.
    """

    text: str
    at: float = field(default_factory=time.time)
    via: str = "popup"
    #: True when this note reached the raising session live (a PTY write or an
    #: in-flight steer) rather than only landing in the mailbox for later.
    delivered_live: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "DecisionNote":
        return cls(
            text=str(raw.get("text") or ""),
            at=float(raw.get("at") or 0.0),
            via=str(raw.get("via") or "popup"),
            delivered_live=bool(raw.get("delivered_live")),
        )


# ── decidability (DC008) ──────────────────────────────────────────────────────
# A card exists to make an ask DECIDABLE. Two shapes defeat that, and both used to
# be storable:
#
#   1. options that are STATUS, not choices ("both are running", "waiting on it").
#      The owner reads them and has nothing to pick — the card pages a human to
#      tell them a fact.
#   2. a card labelled kind='info' that carries options anyway. `kind` only selects
#      the popup HEADER (KIND_HEADER.get in popup.py) — the buttons render either
#      way — while every rule below used to be guarded by kind == "decision". So
#      the label alone bought a rendered chooser with no default_key and no status
#      check: a decidability bypass that looked like a quieter card.
#
# So the rules key on CARRYING OPTIONS, never on the label. If the owner is shown
# buttons, they are being asked to choose, whatever the card calls itself.

_STATUS_ONLY = (
    r"\b(?:is|are)\s+(?:both\s+|still\s+|currently\s+)?running\b",
    r"\bthe only open items?\b",
    r"\beverything else is\b",
    r"\bevery other item\b",
    r"\b(?:is|are)\s+(?:an?\s+)?in[- ]progress\b",
    r"\bwaiting (?:on|for) (?:it|them|that|the run|completion)\b",
    r"\b(?:watched\s+)?background run\b",
)

# Anchored to the START on purpose. An unanchored search exempted labels like
# "I'll finish the merge, restart the worker, and report" — that is the AGENT's
# future work described in passing, not an action the OWNER is being offered.
_ACTION_VERB = re.compile(
    r"^\s*(?:cancel|stop|kill|abort|retry|rerun|re-run|restart|merge|revert|roll ?back|"
    r"deploy|publish|tag|delete|remove|approve|reject|skip|proceed|wait for|escalate|"
    r"pause|resume|force|override|rebuild|redeploy)\b",
    re.IGNORECASE,
)
_START_WITH = re.compile(r"^\s*start with:\s*", re.IGNORECASE)


def _status_only_phrase(label: str) -> str | None:
    """Return the status phrase making `label` undecidable, or None if it is a choice."""
    text = _START_WITH.sub("", label or "")
    if not text.strip():
        return None
    if _ACTION_VERB.search(text):
        return None
    for pattern in _STATUS_ONLY:
        found = re.search(pattern, text, re.IGNORECASE)
        if found:
            return found.group(0)
    return None


#: Upper bound on a stored answer receipt (a real one is ~700 bytes).
_MAX_RECEIPT_BYTES = 8192


def _clean_receipt(raw: Any) -> Optional[dict[str, Any]]:
    """An answer receipt as stored: a dict with ``alg``/``receipt``/``sig`` that
    serialises under the size cap, else None. Shape only -- NOT a verification."""
    if not isinstance(raw, dict) or not {"alg", "receipt", "sig"} <= set(raw):
        return None
    try:
        if len(json.dumps(raw, sort_keys=True)) > _MAX_RECEIPT_BYTES:
            return None
    except (TypeError, ValueError):
        return None
    return dict(raw)


@dataclass
class DecisionCard:
    """A single thing an agent needs a human to decide, know, or unblock."""

    id: str
    title: str
    summary: str = ""
    detail: str = ""
    kind: str = "decision"          # decision | blocked | info | credential
    urgency: str = "normal"
    options: list[DecisionOption] = field(default_factory=list)
    default_key: str = ""
    facts: list[str] = field(default_factory=list)
    notes: list[DecisionNote] = field(default_factory=list)
    source: DecisionSource = field(default_factory=DecisionSource)
    created_at: float = field(default_factory=time.time)
    deadline: Optional[float] = None
    # Promise cards (``kind="promise"``, ``awask promise``): who owes it, to whom,
    # and what must hold for it to count as kept. ``cmd_promise`` has always
    # passed these; the dataclass had lost the fields, so the command raised
    # TypeError before it could record anything -- invisible to the promise
    # sweep, which only reads cards that already reached disk.
    owed_by: str = ""
    owed_to: str = ""
    preconditions: list[str] = field(default_factory=list)
    status: str = STATUS_OPEN
    answer: Optional[str] = None
    answer_note: Optional[str] = None
    answered_at: Optional[float] = None
    answered_via: Optional[str] = None
    #: WHO answered and ON WHAT SURFACE, as the answering surface labelled it.
    #: LABELS for display and fanout -- this file is writable by any agent on the
    #: host, so nothing that gates an irreversible action may read them as proof.
    answered_by: Optional[str] = None
    answered_surface: Optional[str] = None
    #: The SIGNED receipt an attesting surface (Genesis) attached: {alg, kid,
    #: receipt, sig}, Ed25519 with a key only the vault holds. Stored verbatim from
    #: any caller -- the store cannot and does not verify it; verifiers do
    #: (awstorage.attest.verify_receipt) with the published public key.
    answer_receipt: Optional[dict[str, Any]] = None
    #: ADVISORY ONLY: "a receipt is attached". Derived from ``answer_receipt`` on
    #: every read and write (a hand-edited ``true`` is discarded); no verifier
    #: reads it. Kept so UIs can show "signed answer".
    answer_attested: bool = False
    # Credential card fields (kind="credential" only)
    secret_name: Optional[str] = None      # Vault key (e.g., "STRIPE_API_KEY")
    credential_format: Optional[str] = None  # "password" | "api_key" | "totp_seed" | "custom"
    credential_scope: Optional[str] = None   # "platform" | "workspace" | "user"
    credential_description: Optional[str] = None  # Why we need it (displayed to owner)
    credential_preset: Optional[str] = None  # e.g., "proton" for multi-field
    credential_recipe: Optional[str] = None  # id in config/credential_recipes.yaml
    #: Identity of the QUESTION this card asks, chosen by whatever raised it. The
    #: store refuses a second card carrying a key it has already seen, whatever
    #: that card's status — which is what makes an automated producer safe to run
    #: on a loop: it raises on every pass and still yields exactly one card.
    dedupe_key: str = ""
    #: The card-recipe id this card was built from, and the variables it was
    #: built with. Both are persisted because the ANSWER is applied later, in
    #: another process, from the card alone: without them the mapping from an
    #: option key to an action would need external state that may not exist by
    #: the time the owner replies.
    card_recipe: str = ""
    recipe_vars: dict[str, Any] = field(default_factory=dict)
    #: The signed audit of a credential answer — WHAT was vaulted, WHERE, by
    #: which door, and a digest of the value. Never the value itself. It exists
    #: because `CREDENTIAL_ANSWER` is a single constant string: every credential
    #: card that ever closed says exactly the same thing, so the card alone
    #: cannot distinguish "the owner supplied the GitHub secret to the user
    #: lockbox from the window" from "somebody closed the card". A receipt is
    #: the only durable record of which of those happened.
    credential_receipt: Optional[dict[str, Any]] = None
    #: Further sessions blocked on THIS card's answer, beyond ``source``. A
    #: credential ask raised by a second session joins the open card instead of
    #: becoming a second card, and every waiter is resumed when it closes.
    waiters: list[DecisionSource] = field(default_factory=list)
    #: The universe object this card concerns (``svc:Secrets``, ``secret:NAME``,
    #: ``session:<id>``, ``platform``), so a surface can glow the card on it.
    #: UNRELATED to the dedupe "same subject" prefix (``_dedupe_prefix``), which
    #: identifies the question, not the object. "" = not attached to anything;
    #: anything off-grammar is normalised to "" by :func:`normalize_subject`.
    subject: str = ""
    #: An ACTION card's re-probe: ``{"name": "<check id>", "on": ["done", ...]}``.
    #: The name is a key in the host-local check registry
    #: (``adk.decisions.reprobe``), NEVER a command: a card JSON is writable by any
    #: agent on the box, so the capability to run anything must live one hop away
    #: in the operator's registry. When the owner answers with one of ``on``, the
    #: store runs the check, writes the measurement back (fact + note) and steers
    #: the raising session with the result.
    action_check: Optional[dict[str, Any]] = None
    #: Why the store closed this card without the owner answering it. Only ever
    #: set on an auto-retirement (``answered_via="session-gone"``), and only when
    #: the reason is POSITIVE -- the raiser's process is gone and no waiter is
    #: left. A card the owner answered never carries one. It is the audit trail
    #: for the case that otherwise looks silent: "nobody answered this, and it
    #: closed".
    retire_reason: Optional[str] = None
    #: Generated UI: an A2UI v0.9 surface (``adk.decisions.card_ui``) a capable
    #: surface draws instead of the plain card. PRESENTATION ONLY -- every Button
    #: must send ``answer:<an option key>`` (validated on every write), so a ``ui``
    #: can never ask a different question than the card. It records the
    #: ``card_hash`` it was compiled against; a revised card's stale ``ui`` is
    #: detectable (``card_ui.is_current``). Never served for a credential card.
    ui: Optional[dict[str, Any]] = None

    # ── derived helpers ────────────────────────────────────────────────────────

    @property
    def is_open(self) -> bool:
        return self.status == STATUS_OPEN

    @property
    def age_seconds(self) -> float:
        return max(0.0, time.time() - self.created_at)

    @property
    def seconds_left(self) -> Optional[float]:
        if self.deadline is None:
            return None
        return self.deadline - time.time()

    def option(self, key: str) -> Optional[DecisionOption]:
        want = (key or "").strip().lower()
        for opt in self.options:
            if opt.key.lower() == want:
                return opt
        return None

    def recommended_key(self) -> str:
        """The recommended option, falling back to the declared default."""
        for opt in self.options:
            if opt.recommended:
                return opt.key
        return self.default_key

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["options"] = [o.to_dict() for o in self.options]
        data["source"] = self.source.to_dict()
        data["notes"] = [n.to_dict() for n in self.notes]
        data["waiters"] = [w.to_dict() for w in self.waiters]
        return data

    #: What a credential card's answer is allowed to say. The VALUE never travels
    #: through a card — the card is the ask, the vault is the transport.
    CREDENTIAL_ANSWER = "credential_provided"

    def to_dict_safe(self) -> dict[str, Any]:
        """Serialise for anywhere a secret must not go: a log, a wire, a UI.

        `kind="credential"` cards ask the owner for an API key, token or password.
        The value is meant to reach the vault directly and never touch the card —
        but `answer` and `answer_note` are free text on a durable JSON file that
        the daemon serves over HTTP, the popup renders, and the steering mailbox
        copies into a session transcript. One agent writing the secret into the
        answer would persist it to all four at once.

        So this scrubs those two fields, plus any typed note, whenever the card is
        a credential ask. Every other kind is returned unchanged: a normal
        decision's answer is the whole point of reading it.

        `to_dict()` stays verbatim on purpose — the store must round-trip a card
        exactly, and a serialiser that silently dropped fields would corrupt the
        file it just read. Use this at the BOUNDARY, not for persistence.
        """
        data = self.to_dict()
        if (self.kind or "").strip().lower() != "credential":
            return data
        if data.get("answer"):
            data["answer"] = self.CREDENTIAL_ANSWER
        data["answer_note"] = ""
        # A credential ask is drawn by awdesk's masked field and nothing else.
        data["ui"] = None
        data["notes"] = [
            {**note, "text": "[redacted — credential card]"}
            for note in (data.get("notes") or [])
        ]
        return data

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "DecisionCard":
        return cls(
            id=str(raw.get("id") or ""),
            title=str(raw.get("title") or ""),
            summary=str(raw.get("summary") or ""),
            detail=str(raw.get("detail") or ""),
            kind=str(raw.get("kind") or "decision"),
            urgency=str(raw.get("urgency") or "normal"),
            options=[DecisionOption.from_dict(o) for o in (raw.get("options") or [])],
            default_key=str(raw.get("default_key") or ""),
            facts=[str(f) for f in (raw.get("facts") or [])],
            notes=[DecisionNote.from_dict(n) for n in (raw.get("notes") or [])
                   if isinstance(n, dict)],
            source=DecisionSource.from_dict(raw.get("source") or {}),
            created_at=float(raw.get("created_at") or 0.0),
            deadline=(float(raw["deadline"]) if raw.get("deadline") is not None else None),
            owed_by=str(raw.get("owed_by") or ""),
            owed_to=str(raw.get("owed_to") or ""),
            preconditions=[str(p) for p in (raw.get("preconditions") or [])
                           if isinstance(p, (str, int, float))],
            status=str(raw.get("status") or STATUS_OPEN),
            answer=raw.get("answer"),
            answer_note=raw.get("answer_note"),
            answered_at=(
                float(raw["answered_at"]) if raw.get("answered_at") is not None else None
            ),
            answered_via=raw.get("answered_via"),
            answered_by=raw.get("answered_by"),
            answered_surface=raw.get("answered_surface"),
            answer_receipt=_clean_receipt(raw.get("answer_receipt")),
            # Derived, never read: a hand-edited boolean means nothing.
            answer_attested=_clean_receipt(raw.get("answer_receipt")) is not None,
            secret_name=raw.get("secret_name"),
            credential_format=raw.get("credential_format"),
            credential_scope=raw.get("credential_scope"),
            credential_description=raw.get("credential_description"),
            credential_preset=raw.get("credential_preset"),
            credential_recipe=raw.get("credential_recipe"),
            credential_receipt=(raw.get("credential_receipt")
                                if isinstance(raw.get("credential_receipt"), dict)
                                else None),
            dedupe_key=str(raw.get("dedupe_key") or ""),
            card_recipe=str(raw.get("card_recipe") or ""),
            recipe_vars=(dict(raw["recipe_vars"])
                         if isinstance(raw.get("recipe_vars"), dict) else {}),
            waiters=[DecisionSource.from_dict(w) for w in (raw.get("waiters") or [])
                     if isinstance(w, dict)],
            subject=normalize_subject(raw.get("subject")),
            action_check=(dict(raw["action_check"])
                          if isinstance(raw.get("action_check"), dict) else None),
            retire_reason=(
                str(raw["retire_reason"]) if raw.get("retire_reason") else None
            ),
            ui=(dict(raw["ui"]) if isinstance(raw.get("ui"), dict) else None),
        )


def _with_source(card: DecisionCard, source: DecisionSource) -> DecisionCard:
    """A shallow copy of ``card`` routed to ``source`` (fields shared, not copied)."""
    clone = copy.copy(card)
    clone.source = source
    return clone


def _archive_delivered(path: Path) -> Path:
    """Move a mailbox file to its ``delivered/`` sibling (the drains' convention)."""
    try:
        dest_dir = path.parent / "delivered"
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest = dest_dir / path.name
        if dest.exists():
            dest = dest_dir / f"{int(time.time() * 1000)}-{path.name}"
        path.replace(dest)
        return dest
    except OSError:
        return path  # still pending: a duplicate beats a lost answer


class DecisionStore:
    """Disk-backed card store. Safe across processes; cheap enough to poll."""

    def __init__(self, path: Path | str | None = None) -> None:
        self.path = Path(path) if path else decisions_dir()
        self.path.mkdir(parents=True, exist_ok=True)
        # Per DIRECTORY, not per instance: the surfaces that race are separate
        # processes, and two DecisionStore objects in one process race too.
        self._lock = _dir_lock(self.path)
        #: Closed cards the last :meth:`sweep` could not delete because a reader
        #: held them open. Zero after a sweep that removed everything it matched.
        self.last_sweep_busy = 0

    # ── paths ─────────────────────────────────────────────────────────────────

    def _file(self, card_id: str) -> Path:
        if not _ID_RE.match(card_id or ""):
            # Card ids reach this from HTTP and from a CLI argv. Validating the
            # shape here is what stops "../../etc/passwd" being a card id.
            raise DecisionError(f"not a valid card id: {card_id!r}")
        return self.path / f"{card_id}.json"

    # ── writes ────────────────────────────────────────────────────────────────

    def _write(self, card: DecisionCard) -> None:
        target = self._file(card.id)
        tmp = target.with_suffix(f".{os.getpid()}.tmp")
        _durable_write_text(tmp, json.dumps(scrub_surrogates(card.to_dict()), indent=2))
        # Writers are serialised by the directory lock, but READERS are not: the
        # cockpit, the desk tray and the popup poll this directory constantly and
        # take no lock, by design. On Windows a reader with the file momentarily
        # open makes os.replace raise PermissionError [WinError 32], which would
        # surface as an uncaught 500 on an answer that was otherwise valid. The
        # reader's window is microseconds, so a bounded retry closes it; the
        # final attempt is left to raise so a REAL permission problem is not
        # silently retried away.
        deadline = time.monotonic() + 2.0
        while True:
            try:
                os.replace(tmp, target)
                return
            except PermissionError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.01)

    def create(self, card: DecisionCard, *, blocking: bool = False) -> DecisionCard:
        """Persist a new card, minting an id if it has none.

        A card carrying a ``dedupe_key`` is raised AT MOST ONCE. Two guards, in
        order, and both return the card that already exists while writing
        nothing — the caller can tell the difference because the object it gets
        back is not the object it passed in:

        1. **Same key, open or ANSWERED.** An answered card with this key means
           the question was already decided. Without this, an automated producer
           raising on every pass would raise a fresh card the moment the owner
           answered the last one — a storm that answering makes worse. A
           CANCELLED, superseded or EXPIRED card decided nothing, so its key is
           released (:data:`DEDUPE_RELEASED_STATUSES`) and the next raise is a
           new card: a silently withdrawn card must not swallow a real future ask.
        2. **No second OPEN card for the same subject**, whatever the rest of
           the key says. This covers the case the first guard cannot: a producer
           recomputing part of its own key while a card is open.

        A ``kind="credential"`` card is keyed by :func:`credential_dedupe_key`
        (secret family + scope) whatever key it arrived with, and matches only
        an OPEN card: the new session is added to that card's ``waiters`` so
        both resume when the owner answers. An answered credential re-raised
        means the stored value is needed again, so that is a new card.
        ``blocking=True`` (the raiser waits on the answer) makes a credential ask
        default to ``high`` urgency.

        ``subject`` (the universe object this card concerns) is normalised by
        :func:`normalize_subject`; a credential ask with none defaults to
        ``secret:<secret_name>``. It plays no part in either dedupe guard.

        Both guards are a read-then-write, and the producer that raises them is a
        FRESH PROCESS on every failing pass, so the scan and the write are held
        under the directory lock (an OS file lock). Without it, overlapping
        raises each read "no card yet" and each wrote one — measured at 4-6 cards
        for a single streak, which is precisely the storm the dedupe key exists
        to prevent.
        """
        card.subject = normalize_subject(card.subject)
        if (not card.subject and (card.kind or "").strip().lower() == "credential"
                and card.secret_name):
            card.subject = normalize_subject(f"secret:{card.secret_name}")
        with self._lock:
            if (card.kind or "").strip().lower() == "credential":
                family = credential_dedupe_key(card)
                if family:
                    card.dedupe_key = family
                if blocking and card.urgency in ("low", "normal"):
                    card.urgency = "high"
                if family:
                    joined = self._join_credential_ask(family, card)
                    if joined is not None:
                        return joined
            elif card.dedupe_key:
                existing = self.find_by_dedupe_key(card.dedupe_key, live_only=True)
                if existing is not None:
                    print(f"[decisions] dedupe hit {existing.id} ({existing.status})",
                          file=sys.stderr)
                    return existing
                prefix = self._dedupe_prefix(card)
                if prefix:
                    open_card = self.find_open_by_dedupe_prefix(prefix)
                    if open_card is not None:
                        print(f"[decisions] dedupe hit {open_card.id} (open, same subject)",
                              file=sys.stderr)
                        return open_card
            if not card.id:
                for _ in range(50):
                    candidate = _new_id()
                    if not (self.path / f"{candidate}.json").exists():
                        card.id = candidate
                        break
                else:
                    raise DecisionError("could not mint an unused card id")
            self._validate(card)
            if self._grouping_enabled():
                twin = self._group_new(card)
                if twin is not None:
                    return twin
            self._write(card)
            return card

    def _join_credential_ask(self, family: str,
                             card: DecisionCard) -> Optional[DecisionCard]:
        """Fold a credential raise into the OPEN card of its family (lock held).

        Returns the open card -- with ``card.source`` added to its waiters, and
        its urgency raised to the new ask's when that is higher -- or None when
        the family has no open card.
        """
        existing = self.find_open_by_dedupe_key(family)
        if existing is None:
            return None
        changed = False
        new_src = card.source
        known = {existing.source.session_id} | {w.session_id for w in existing.waiters}
        if new_src.session_id and new_src.session_id not in known:
            existing.waiters.append(new_src)
            self._register_steer_waiter(existing.id, new_src)
            changed = True
        if URGENCY_RANK.get(card.urgency, 2) < URGENCY_RANK.get(existing.urgency, 2):
            existing.urgency = card.urgency
            changed = True
        if changed:
            self._write(existing)
        print(f"[decisions] credential ask joined {existing.id} ({family}, "
              f"{1 + len(existing.waiters)} waiting)", file=sys.stderr)
        return existing

    #: Card grouping at raise time (adk.decisions.grouping): a newer card in a
    #: series supersedes the older open one, and a cross-source duplicate of an
    #: open card collapses into the richer of the two. Off with
    #: ``AWASK_GROUPING=0`` (read per raise) or by setting this False on an
    #: instance; None defers to the environment.
    group_on_create: Optional[bool] = None

    def _grouping_enabled(self) -> bool:
        if self.group_on_create is not None:
            return bool(self.group_on_create)
        return os.environ.get("AWASK_GROUPING", "1").strip() != "0"

    def _group_new(self, card: DecisionCard) -> Optional[DecisionCard]:
        """Apply grouping for a card about to be written (lock held).

        Returns the existing open twin when ``card`` is a cross-source duplicate
        no richer than it -- the twin then records the new raise as a fact, and
        nothing new is written. Otherwise withdraws what ``card`` supersedes,
        each with a note naming ``card``, and returns None. A grouping failure
        never blocks a raise: it is printed and the card is written as-is.
        """
        try:
            from adk.decisions.grouping import carried_handles, plan_for_new
            open_cards = [c for c in (self._read_file(t, st) for t, st in self._scan())
                          if c is not None and c.is_open]
            twin, todo = plan_for_new(card, open_cards, time.time())
        except Exception as exc:  # noqa: BLE001 - a raise must survive grouping
            print(f"[decisions] grouping skipped ({exc.__class__.__name__}: {exc})",
                  file=sys.stderr)
            return None
        if twin is not None:
            self.add_facts(twin.id, [f"raised again as {card.title!r}"[:240]]
                           + carried_handles(card, twin))
            print(f"[decisions] grouped into {twin.id} (same subject, richer card)",
                  file=sys.stderr)
            return self.get(twin.id) or twin
        card.facts.extend(f for f in todo.facts.get(card.id, []) if f not in card.facts)
        for cid, (rule, note) in todo.withdraw.items():
            try:
                self.cancel(cid, note=f"grouping {rule}: {note}")
            except DecisionError as exc:
                print(f"[decisions] could not withdraw {cid}: {exc}", file=sys.stderr)
        return None

    @staticmethod
    def _dedupe_prefix(card: DecisionCard) -> str:
        """The "same subject" prefix of this card's key, or "" when it has none.

        Asked of the recipe layer rather than derived textually: the key's own
        tail can legitimately contain the separator (an ISO timestamp carries
        ``+00:00``), so splitting on it here would produce a prefix that matches
        nothing and a guard that silently never fires.
        """
        if not (card.card_recipe or "").strip():
            return ""
        try:
            from adk.decisions.card_recipes import dedupe_prefix
        except ImportError as exc:
            # NOT the same as an unhappy recipe. The module being ABSENT means the
            # package was built without it — a packaging accident, in which
            # `_apply_card_recipe` will silently do nothing too, so every card
            # this producer raises will be answered and no action will ever run.
            # Swallowing it left a clean-checkout install looking healthy on
            # every local check and inert in production, so it is said out loud.
            print(f"[decisions] card_recipes is MISSING from this build ({exc}): "
                  f"dedupe guard 2 is off and answering {card.card_recipe!r} cards "
                  "will run NOTHING", file=sys.stderr)
            return ""
        try:
            return dedupe_prefix(card.card_recipe, card.recipe_vars or {})
        except Exception as exc:  # noqa: BLE001 - a raise must survive a bad recipe
            # An unhappy recipe costs the SECOND guard only; the exact-key guard
            # above has already run and needs nothing. Still named, because a
            # guard that is off is not the same as a guard that found nothing.
            print(f"[decisions] dedupe prefix unavailable for {card.card_recipe!r} "
                  f"({exc.__class__.__name__}: {exc}); guard 2 skipped",
                  file=sys.stderr)
            return ""

    def find_by_dedupe_key(self, key: str, *,
                           live_only: bool = False) -> Optional[DecisionCard]:
        """The card carrying this key, or None.

        Any status by default. With ``live_only`` a card whose status released
        the key (:data:`DEDUPE_RELEASED_STATUSES`) is skipped, and an open card
        is preferred over an answered one -- a released key can be re-raised, so
        one key may name several cards over time.
        """
        want = (key or "").strip()
        if not want:
            return None
        found: Optional[DecisionCard] = None
        for target, st in self._scan():
            card = self._read_file(target, st)
            if card is None or card.dedupe_key != want:
                continue
            if not live_only:
                return card
            if (card.status in DEDUPE_RELEASED_STATUSES
                    and card.answered_via != CANCEL_VIA_OWNER):
                continue
            if card.is_open:
                return card
            found = found or card
        return found

    def find_open_by_dedupe_key(self, key: str) -> Optional[DecisionCard]:
        """The OPEN card carrying exactly this key, or None."""
        want = (key or "").strip()
        if not want:
            return None
        for target, st in self._scan():
            card = self._read_file(target, st)
            if card is not None and card.is_open and card.dedupe_key == want:
                return card
        return None

    def find_open_by_dedupe_prefix(self, prefix: str) -> Optional[DecisionCard]:
        """The OPEN card whose key starts with this prefix, or None."""
        want = (prefix or "").strip()
        if not want:
            return None
        for target, st in self._scan():
            card = self._read_file(target, st)
            if card is None or not card.is_open:
                continue
            if card.dedupe_key.startswith(want):
                return card
        return None

    @staticmethod
    def _validate(card: DecisionCard) -> None:
        if card.dedupe_key and not _DEDUPE_RE.match(card.dedupe_key):
            raise DecisionError(
                f"dedupe_key {card.dedupe_key!r} is not the allowed shape "
                "(letters, digits and : . _ @ + -, up to 160 characters)")
        if not card.title.strip():
            raise DecisionError("a card must have a title — that is the whole point")
        if card.urgency not in URGENCIES:
            raise DecisionError(f"urgency must be one of {URGENCIES}, got {card.urgency!r}")
        if card.action_check is not None:
            spec = card.action_check
            name = str((spec or {}).get("name") or "").strip() if isinstance(spec, dict) else ""
            if not name:
                raise DecisionError(
                    "action_check must be {\"name\": <registered check id>} — the card "
                    "names a check, it never carries a command")

        # Credential-specific validation
        if card.kind == "credential":
            if card.ui is not None:
                raise DecisionError(
                    'kind="credential" must not carry ui; a credential ask is drawn '
                    'only by the masked field'
                )
            if card.options:
                raise DecisionError(
                    'kind="credential" must not have options; '
                    'credential value is entered via secure_prompt.py, not from card options'
                )
            if card.default_key:
                raise DecisionError(
                    'kind="credential" must not have default_key; '
                    'credentials are not optional answers'
                )
            if not card.secret_name:
                raise DecisionError(
                    'kind="credential" requires secret_name field '
                    '(vault key like "STRIPE_API_KEY")'
                )
            if not card.credential_format:
                raise DecisionError(
                    'kind="credential" requires credential_format '
                    '("password", "api_key", "totp_seed", or "custom")'
                )
            if not card.credential_description:
                raise DecisionError(
                    'kind="credential" requires credential_description '
                    '(explain to owner why we need this credential)'
                )
            # Scope is validated against CallerContext at raise time, not here
            return  # Skip the rest of validation for credential cards

        # Decision/info/blocked card validation
        keys = [o.key.lower() for o in card.options]
        if len(keys) != len(set(keys)):
            raise DecisionError("two options share a key; the owner could not pick between them")
        if card.kind == "decision" and not card.options:
            raise DecisionError("a decision card with no options is prose — use kind='info'")
        if card.kind == "info" and card.options:
            raise DecisionError(
                "an info card with options is a decision — the popup renders those buttons "
                "regardless of kind, so use kind='decision' and satisfy its rules"
            )
        for opt in card.options:
            phrase = _status_only_phrase(opt.label)
            if phrase:
                raise DecisionError(
                    f"option {opt.key!r} states status, not a choice ({phrase!r}). A card "
                    f"whose options the owner cannot pick between is a notification — "
                    f"use kind='info' with no options"
                )
        if card.default_key and not card.option(card.default_key):
            raise DecisionError(
                f"default_key {card.default_key!r} is not one of the options "
                f"({', '.join(o.key for o in card.options) or 'none'})"
            )
        if card.options and not card.default_key:
            # The default is what makes a card safe to ignore. Refusing to store a
            # card without one is what keeps that property true in practice.
            raise DecisionError(
                "a card offering options must declare default_key — 'what happens if the owner "
                "never answers' is the field that makes the card safe to ignore"
            )
        if card.ui is not None:
            from adk.decisions.card_ui import validate_bindings

            problems = validate_bindings(card)
            if problems:
                raise DecisionError("ui does not bind to this card: " + "; ".join(problems))

    # ── reads ─────────────────────────────────────────────────────────────────

    def get(self, card_id: str) -> Optional[DecisionCard]:
        target = self._file(card_id)
        if not target.exists():
            return None
        return self._read_file(target)

    @staticmethod
    def _read_raw(target: Path, st: Optional[os.stat_result] = None) -> Optional[dict[str, Any]]:
        """The parsed, surrogate-scrubbed JSON of one card file, or None.

        Served from ``_RAW_CACHE`` while the file's (mtime, size) is unchanged.
        The returned dict is SHARED with the cache: never mutate it (callers go
        through :meth:`_read_file`, which builds the card from a deep copy).
        A stat taken just before a concurrent rewrite can pair the old signature
        with the new content; the next call sees a different signature and
        re-reads, so a stale entry can never outlive one call.
        """
        folder, name = str(target.parent), target.name
        try:
            st = st if st is not None else target.stat()
        except OSError:
            with _RAW_CACHE_LOCK:
                _RAW_CACHE.get(folder, {}).pop(name, None)
            return None
        sig = (st.st_mtime_ns, st.st_size)
        with _RAW_CACHE_LOCK:
            hit = _RAW_CACHE.get(folder, {}).get(name)
        if hit is not None and (hit[0], hit[1]) == sig:
            return hit[2]
        try:
            raw = scrub_surrogates(json.loads(target.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            # A half-written or hand-mangled card must not take the list down with
            # it. The caller sees one fewer card, not zero cards. Not cached: the
            # next call retries, and a writer finishing makes it readable.
            return None
        if not isinstance(raw, dict):
            return None
        raw = scrub_surrogates(raw)
        with _RAW_CACHE_LOCK:
            _RAW_CACHE.setdefault(folder, {})[name] = (sig[0], sig[1], raw)
        return raw

    def _scan(self) -> list[tuple[Path, Optional[os.stat_result]]]:
        """Every ``d-*.json`` card file, sorted by name, with its stat when known.

        ``os.scandir`` rather than ``glob`` + a stat per file: on Windows the
        directory listing already carries size and mtime, so ``DirEntry.stat()``
        makes no extra syscall. Also prunes cache entries for deleted cards.
        """
        found: list[tuple[Path, Optional[os.stat_result]]] = []
        try:
            with os.scandir(self.path) as it:
                for entry in it:
                    name = entry.name
                    if not (name.startswith("d-") and name.endswith(".json")):
                        continue
                    try:
                        st: Optional[os.stat_result] = entry.stat()
                    except OSError:
                        st = None
                    found.append((self.path / name, st))
        except OSError:
            return []
        found.sort(key=lambda pair: pair[0].name)
        names = {p.name for p, _ in found}
        with _RAW_CACHE_LOCK:
            cached = _RAW_CACHE.get(str(self.path))
            if cached:
                for gone in [n for n in cached if n not in names]:
                    cached.pop(gone, None)
        return found

    @classmethod
    def _read_file(cls, target: Path,
                   st: Optional[os.stat_result] = None) -> Optional[DecisionCard]:
        raw = cls._read_raw(target, st)
        if raw is None:
            return None
        try:
            # A deep copy: callers mutate the card they get (answer, expire),
            # and the cached dict must stay what is on disk.
            card = DecisionCard.from_dict(copy.deepcopy(raw))
        except Exception:
            # from_dict trusts the SHAPE of every inner field: a non-dict
            # ``source`` or ``options`` entry raises AttributeError, a
            # non-numeric ``created_at`` raises ValueError, a non-iterable
            # ``facts`` raises TypeError. Catching only json's errors above let
            # one mangled neighbour take down a whole operation — and since the
            # dedupe guards parse every neighbour BEFORE writing, that turned
            # one bad file into "no card can be raised at all", with a traceback
            # naming a file the caller never asked about. Skipping is what the
            # module docstring already promises: one fewer card, never zero.
            return None
        return card if card.id else None

    def list(
        self,
        *,
        status: str | Iterable[str] | None = STATUS_OPEN,
        session_id: str = "",
        newest_first: bool = False,
        order: str = "age",
    ) -> list[DecisionCard]:
        """Cards matching a filter, oldest first by default.

        Oldest-first is deliberate: the card that has been blocking longest is the
        one you most need to see, so it must not be pushed off the bottom of a
        cockpit row or a toast that shows only the first entry. ``order="queue"``
        returns :func:`rank` instead -- the one ordering every surface shares.
        ``order="surface"`` returns :func:`surface_order`, the ONE-CARD order
        (needs-you kinds, then urgency, then newest first).
        """
        if order not in ("age", "queue", "surface"):
            raise DecisionError(
                f"order must be 'age', 'queue' or 'surface', got {order!r}")
        wanted: Optional[set[str]]
        if status is None:
            wanted = None
        elif isinstance(status, str):
            wanted = {status}
        else:
            wanted = set(status)

        out: list[DecisionCard] = []
        for target, st in self._scan():
            if wanted is not None:
                # Pre-filter on the cached raw status so a poll for open cards
                # does not build ~1400 closed ones to throw away. An OPEN card is
                # never skipped here: it may expire into a wanted status below;
                # a closed card cannot change status by being read.
                raw = self._read_raw(target, st)
                if raw is None:
                    self._quarantine_if_corrupt(target, st)
                    continue
                status_raw = str(raw.get("status") or STATUS_OPEN)
                if status_raw != STATUS_OPEN and status_raw not in wanted:
                    continue
            card = self._read_file(target, st)
            if card is None:
                if wanted is None:
                    self._quarantine_if_corrupt(target, st)
                continue
            if self._expire_if_due(card):
                pass  # status is now 'expired'; the filter below decides visibility
            if wanted is not None and card.status not in wanted:
                continue
            if session_id and card.source.session_id != session_id:
                continue
            out.append(card)
        if order == "queue":
            return rank(out)
        if order == "surface":
            return surface_order(out)
        out.sort(key=lambda c: c.created_at, reverse=newest_first)
        return out

    # ── corrupt cards ─────────────────────────────────────────────────────────

    @staticmethod
    def _unparseable(data: bytes) -> bool:
        """True when ``data`` is not a JSON object (NUL-filled, truncated, mangled)."""
        if not data.strip(b"\x00 \t\r\n"):
            return True
        try:
            raw = json.loads(data.decode("utf-8"))
        except ValueError:  # UnicodeDecodeError and JSONDecodeError are both ValueError
            return True
        return not isinstance(raw, dict)

    def _quarantine_if_corrupt(self, target: Path,
                               st: Optional[os.stat_result] = None) -> Optional[Path]:
        """Move an old, unparseable card into ``corrupt/``. Returns the new path.

        Judged again UNDER the directory lock from fresh bytes, because the
        lock-free read that flagged it may have raced a writer: a card rewritten
        between that read and this move must stay where it is. A read error
        (the file busy or gone) is not corruption and leaves the file alone, and
        so does a parseable card whose SHAPE ``from_dict`` rejects -- that can be
        a newer writer's schema, not damage.
        """
        try:
            st = st if st is not None else target.stat()
        except OSError:
            return None
        if time.time() - st.st_mtime < CORRUPT_MIN_AGE_SECONDS:
            return None
        with self._lock:
            try:
                data = target.read_bytes()
            except OSError:
                return None
            if not self._unparseable(data):
                return None
            dest_dir = self.path / CORRUPT_DIRNAME
            try:
                dest_dir.mkdir(parents=True, exist_ok=True)
                dest = dest_dir / target.name
                if dest.exists():
                    dest = dest_dir / f"{int(time.time() * 1000)}-{target.name}"
                os.replace(target, dest)
            except OSError as exc:
                logger.warning("decision card %s is corrupt and could not be "
                               "quarantined: %s", target.name, exc)
                return None
        with _RAW_CACHE_LOCK:
            _RAW_CACHE.get(str(self.path), {}).pop(target.name, None)
        logger.warning("decision card %s was unparseable (%d bytes, %d NUL) and was "
                       "moved to %s -- whatever it held is lost", target.name,
                       len(data), data.count(b"\x00"), dest)
        return dest

    def quarantine_corrupt(self) -> list[str]:
        """Quarantine every old unparseable card now. Returns the moved names."""
        moved: list[str] = []
        for target, st in self._scan():
            if self._read_raw(target, st) is not None:
                continue
            if self._quarantine_if_corrupt(target, st) is not None:
                moved.append(target.name)
        return moved

    def corrupt_cards(self) -> list[str]:
        """Names of every card file sitting in ``corrupt/``, sorted. Empty when none."""
        folder = self.path / CORRUPT_DIRNAME
        try:
            return sorted(p.name for p in folder.iterdir() if p.is_file())
        except OSError:
            return []

    def sweep_stale_tmp(self, *, older_than: float = STALE_TMP_SECONDS) -> int:
        """Delete scratch ``*.tmp`` files a dead writer left behind. Returns the count."""
        removed = 0
        cutoff = time.time() - older_than
        try:
            with os.scandir(self.path) as it:
                entries = [e for e in it if e.name.endswith(".tmp")]
        except OSError:
            return 0
        for entry in entries:
            try:
                if not entry.is_file() or entry.stat().st_mtime >= cutoff:
                    continue
                os.unlink(entry.path)
                removed += 1
            except OSError:
                continue  # busy or already gone; the next sweep retries
        return removed

    def _retire_reason_if_gone(self, card: DecisionCard,
                               now: float) -> Optional[str]:
        """The audit reason when ``card`` may auto-retire at ``now``, else None.

        THE one requester-gone rule, shared by :meth:`retire_gone`,
        :meth:`retire_stale` and :meth:`_expire_if_due` so no two sweeps can
        disagree about a card:

        * ``credential`` never retires on its raiser's death -- the secret
          outlives the session that first wanted it;
        * a **permission grant** whose session/pid is recorded retires
          IMMEDIATELY (no age gate) once that requester is provably gone: a
          grant for a dead session can never be acted on;
        * a **permission grant with NO requester recorded** (every card raised
          before 2026-11-20) retires on :func:`unbound_grant_ttl_seconds` --
          it can never be answered into anything that names a caller, but the
          grant is not "provably dead" either, so it is not closed at once;
        * anything else retires past its KIND'S TTL (:func:`kind_ttl_seconds`)
          -- 12 h for a blocked session, 6 h for info, the store's retire
          window otherwise.

        Otherwise POSITIVE proof only: the requester must be provably gone AND
        no waiter may still be alive. An unmeasurable, RECORDED requester is
        never "gone", so a card whose liveness cannot be read keeps sitting in
        the queue -- hiding a real ask is far worse than carrying a dead one for
        another hour.
        """
        kind = (card.kind or "").strip().lower()
        if kind == "credential":
            return None
        grant = is_permission_grant(card)
        try:
            from adk.decisions import liveness
        except ImportError:  # pragma: no cover - packaging accident
            return None
        created = float(card.created_at or 0.0)
        if grant:
            bound = bool(liveness.requester_session(card)) or liveness.requester_pid(card) > 0
            if not bound:
                ttl = unbound_grant_ttl_seconds()
                if now < created + ttl:
                    return None
                for waiter in card.waiters or ():
                    if liveness.waiter_alive(waiter):
                        return None
                return ("requester gone: no session was recorded on this grant "
                        f"after {ttl / 3600:g}h, so it names no caller")
            if not liveness.raiser_gone(card):
                return None
            for waiter in card.waiters or ():
                if liveness.waiter_alive(waiter):
                    return None
            return "requester gone"
        ttl = kind_ttl_seconds(kind)
        if ttl is None or now < created + float(ttl):
            return None
        if not liveness.raiser_gone(card):
            return None
        for waiter in card.waiters or ():
            if liveness.waiter_alive(waiter):
                return None
        who = liveness.requester_label(card) or "the raising session"
        return (f"requester gone: {who} was not left after "
                f"{float(ttl) / 3600:g}h; the declared default applied")

    def _retire(self, card: DecisionCard, reason: str, now: float, *,
                via: str = "session-gone",
                note: str = ("no live session was left to read the answer; "
                             "the declared default applied")) -> bool:
        """Close ``card`` as expired on a dead requester. Returns True when it did."""
        with self._lock:
            fresh = self.get(card.id)
            if fresh is None or not fresh.is_open:
                return False
            fresh.status = STATUS_EXPIRED
            fresh.answer = fresh.default_key or None
            fresh.answered_at = now
            fresh.answered_via = via
            fresh.answer_note = note
            fresh.retire_reason = reason
            self._write(fresh)
            card.status = fresh.status
            card.answer = fresh.answer
            card.answered_at = fresh.answered_at
            card.answered_via = fresh.answered_via
            card.answer_note = fresh.answer_note
            card.retire_reason = fresh.retire_reason
        self._apply_card_recipe(card)
        self._sync_relay(card)
        return True

    def retire_stale(self, now: Optional[float] = None,
                     max_age_h: Optional[float] = None,
                     *, dry_run: bool = False) -> list[DecisionCard]:
        """Retire open cards that no session can act on any more.

        The queue accumulates asks raised by sessions that then died: the card
        stays "open" forever because nothing will ever answer it, and it pins
        itself above every live ask. This closes exactly those -- an open card,
        older than ``max_age_h``, whose requester is PROVABLY gone and which has
        no live waiter -- as ``expired`` with its declared default applied and
        the reason on the card.

        The eligibility is :meth:`_retire_reason_if_gone`, the SAME rule
        :meth:`retire_gone` applies on every daemon sweep: a credential ask is
        never eligible; a permission grant is eligible AT ONCE (no age gate, and
        ``max_age_h`` does not apply to it) because a grant for a dead session
        can never be acted on; every other kind past its OWN TTL.

        ``dry_run`` returns the cards it WOULD retire and writes nothing.

        ``max_age_h`` defaults to the store's retire window, never a second
        hardcoded 24h, so lowering the threshold changes what the scan window
        looks at too.
        """
        t = time.time() if now is None else float(now)
        if max_age_h is None:
            max_age_h = retire_after_seconds() / 3600.0
        cutoff = t - max(0.0, float(max_age_h)) * 3600
        out: list[DecisionCard] = []
        for target, st in self._scan():
            card = self._read_file(target, st)
            if card is None or not card.is_open:
                continue
            grant = is_permission_grant(card)
            if not grant and float(card.created_at or 0.0) > cutoff:
                continue
            reason = self._retire_reason_if_gone(card, t)
            if reason is None:
                continue
            if dry_run:
                card.retire_reason = reason
                out.append(card)
                continue
            if grant:
                via = "requester-gone"
                note = "the requester is gone; a permission grant for a dead " \
                       "session is never granted (nothing changed)"
            else:
                via = "session-gone"
                note = ("no live session was left to read the answer; "
                        "the declared default applied")
            if self._retire(card, reason, t, via=via, note=note):
                out.append(card)
        return out

    def is_actionable(self, card: DecisionCard) -> bool:
        """Can anyone still act on ``card``? See :func:`is_actionable`."""
        return is_actionable(card)

    def retire_gone(self, now: Optional[float] = None,
                    *, dry_run: bool = False) -> list[DecisionCard]:
        """Retire every open card whose REQUESTER is provably gone.

        This is the DAEMON-SWEEP door (``delivery.sweep`` calls it before every
        escalation pass) and it applies :meth:`_retire_reason_if_gone` with no
        extra age window:

        1. A **permission-grant** card (``source.agent="claude-permission-grant"``,
           :func:`is_permission_grant`) closes AT ONCE with ``retire_reason``
           "requester gone". Granting would write an allow rule for a session
           that no longer exists; the card can never be acted on again.
        2. Any other non-credential card closes once it is older than its
           KIND'S TTL (:func:`kind_ttl_seconds`) -- 12 h for a blocked session,
           6 h for info, the store's retire window otherwise. A credential ask is
           never retired this way: the secret outlives the session that asked.

        Both close as ``expired`` with the declared default applied (a permission
        grant's default is "deny", i.e. nothing is granted), ``answered_via``
        ``"requester-gone"``, and the requester named on the card. Every surface
        then stops counting it and the delivery sweep has nothing left to push.
        Retiring releases the dedupe key, so a LIVE session raising the same ask
        again still gets a fresh card.

        ``dry_run`` returns the cards it would retire and writes nothing.
        """
        t = time.time() if now is None else float(now)
        out: list[DecisionCard] = []
        for target, st in self._scan():
            # Pre-filter on the cached raw status: this runs every sweep, and
            # building every CLOSED card to throw it away is how the store got
            # slow enough to time out its whole sweep once (see sweep()).
            raw = self._read_raw(target, st)
            if raw is None or str(raw.get("status") or STATUS_OPEN) != STATUS_OPEN:
                continue
            card = self._read_file(target, st)
            if card is None or not card.is_open:
                continue
            reason = self._retire_reason_if_gone(card, t)
            if reason is None:
                continue
            if dry_run:
                card.retire_reason = reason
                out.append(card)
                continue
            if is_permission_grant(card):
                note = ("the requester is gone; a permission grant for a dead "
                        "session is never granted (nothing changed)")
            else:
                note = ("no live session was left to read the answer; "
                        "the declared default applied")
            if self._retire(card, reason, t, via="requester-gone", note=note):
                out.append(card)
        return out

    def _expire_if_due(self, card: DecisionCard) -> bool:
        """Flip an overdue open card to expired, applying its default. Returns True
        if this call performed the transition."""
        if not card.is_open:
            return False
        now = time.time()
        due = card.deadline
        info_ttl = due is None and card.kind == "info"
        retirement = False
        retire_reason: Optional[str] = None
        if info_ttl:
            # Context, not a question: closes on its own (INFO_TTL_SECONDS).
            due = card.created_at + info_ttl_seconds()
        elif due is None:
            # No deadline, so nothing would ever close it. Retire it when nobody
            # is left who could answer -- the SAME one rule `retire_gone` and
            # `retire_stale` apply, so the queue looks the same whether or not
            # the sweep has run.
            retire_reason = self._retire_reason_if_gone(card, now)
            if retire_reason is not None:
                # Due NOW: _retire_reason_if_gone has already enforced the
                # eligibility window (a permission grant at once, every other
                # kind past its own TTL). Re-imposing `created_at + retire window`
                # here made the READ path disagree with the sweep -- a dead
                # grant stayed visible to any surface that only listed the store.
                due = now
                retirement = True
        if due is None or now < due:
            return False
        with self._lock:
            fresh = self.get(card.id)
            if fresh is None or not fresh.is_open:
                return False
            fresh.status = STATUS_EXPIRED
            fresh.answer = fresh.default_key or None
            fresh.answered_at = time.time()
            if info_ttl:
                fresh.answered_via = "info-ttl"
                fresh.answer_note = ("context card closed on its own after "
                                     f"{info_ttl_seconds() / 3600:g}h; it was never a question")
            elif retirement:
                if is_permission_grant(fresh):
                    # Same provenance and note `retire_gone` records, so the
                    # audit trail does not depend on WHICH sweep closed the card.
                    fresh.answered_via = "requester-gone"
                    fresh.answer_note = ("the requester is gone; a permission grant "
                                         "for a dead session is never granted "
                                         "(nothing changed)")
                else:
                    fresh.answered_via = "session-gone"
                    fresh.answer_note = ("no live session was left to read the answer; "
                                         "the declared default applied")
                fresh.retire_reason = retire_reason
            else:
                fresh.answered_via = "deadline"
                fresh.answer_note = "no answer before the deadline; the declared default applied"
            self._write(fresh)
            card.status = fresh.status
            card.answer = fresh.answer
            card.answered_at = fresh.answered_at
            card.answered_via = fresh.answered_via
            card.answer_note = fresh.answer_note
            card.retire_reason = fresh.retire_reason
        # Outside the lock and outside the `if`: an expiry IS an answer (the
        # declared default), so it goes through the same action hook every other
        # answer path does. The default's action is None by construction, so this
        # can never spawn anything — but routing it here rather than exempting it
        # is what keeps "every transition applies the answer" true with no
        # special case to remember.
        self._apply_card_recipe(card)
        self._sync_relay(card)
        return True

    # ── answering ─────────────────────────────────────────────────────────────

    @staticmethod
    def _sync_relay(card: DecisionCard) -> None:
        """Tell the relay's card message about a transition. Never blocks, never raises.

        Every transition (answer, cancel, resolve, deadline) calls this, so the ONE
        relay message flips to its closed state wherever it is open -- the desk,
        the browser, a phone. It runs in a daemon thread and is a no-op when no
        relay is configured; a lost push is repaired by the relay's own poll.
        """
        try:
            from adk.decisions.relay_post import sync_card
        except ImportError:
            return
        try:
            sync_card(card)
        except Exception as exc:  # pragma: no cover - the transition must survive this
            print(f"[decisions] relay sync hook failed for {card.id}: "
                  f"{exc.__class__.__name__}: {exc}", file=sys.stderr)

    def _apply_card_recipe(self, card: DecisionCard) -> None:
        """Turn a closed card's answer into the action its recipe promised.

        It lives in the TRANSITION, not in the delivery path, because these cards
        have no session: the steering-mailbox write returns early for a card with
        no session id, so a hook hung off delivery would never run for exactly
        the cards that need it. Here it runs for every answer path there is — the
        window, a chat reply, a terminal reply, a deadline — without any of them
        knowing it exists.

        Never raises, and never undoes the answer: the answer is already on disk
        before this is called, and a failed action is recorded as a note.
        """
        if not (card.card_recipe or "").strip():
            return
        try:
            try:
                from adk.decisions.card_recipes import apply_answer
            except ImportError as exc:
                # The module is ABSENT from this build. Every answer to a recipe
                # card is then recorded and nothing runs — which looked identical
                # to success on every surface, because the card really is
                # answered. The failure goes ON THE CARD, not only to a stderr
                # nobody is reading: a note is the one place all four surfaces
                # (window, chat, terminal, desk) already render.
                why, applied = (
                    f"NOT APPLIED — card_recipes is missing from this build ({exc})",
                    False,
                )
            else:
                applied, why = apply_answer(card)
            if not why:
                return
            prefix = "- Steerback: " if applied else "- Steerback FAILED: "
            with self._lock:
                fresh = self.get(card.id)
                if fresh is None:
                    return
                fresh.notes.append(DecisionNote(text=f"{prefix}{why}", via="steerback"))
                self._write(fresh)
                card.notes = fresh.notes
        except Exception as exc:  # pragma: no cover - the answer must survive this
            print(f"[decisions] card recipe hook failed for {card.id}: "
                  f"{exc.__class__.__name__}: {exc}", file=sys.stderr)

    def _apply_action_check(self, card: DecisionCard) -> None:
        """Run the check an ACTION card named, when the answer says it is done.

        Called from the same transition as :meth:`_apply_card_recipe`, for the
        same reason: every answer path passes through here. The module is loaded
        lazily because ``awask`` ships this store with a stdlib-only rule and the
        re-probe must never be imported at module load.

        Never raises. A failed probe is a measurement, not a reason to undo the
        owner's answer — the answer is already durable before this runs.
        """
        if not isinstance(card.action_check, dict) or not card.action_check:
            return
        try:
            from adk.decisions import reprobe

            reprobe.run_and_record(self, card)
        except Exception as exc:  # pragma: no cover - the answer must survive this
            print(f"[decisions] action-check hook failed for {card.id}: "
                  f"{exc.__class__.__name__}: {exc}", file=sys.stderr)

    def answer(
        self,
        card_id: str,
        choice: str,
        *,
        note: str = "",
        via: str = "cli",
        deliver: bool = True,
        receipt: Optional[dict[str, Any]] = None,
        answered_by: Optional[str] = None,
        answered_surface: Optional[str] = None,
        answer_receipt: Optional[dict[str, Any]] = None,
    ) -> DecisionCard:
        """Record an answer and deliver it to the raising session.

        ``answered_by`` / ``answered_surface`` are the answering surface's LABELS;
        ``answer_receipt`` is its SIGNED receipt, stored verbatim (a malformed or
        oversized one is dropped). None of them is verified here -- see the field
        docs on DecisionCard.

        Compare-and-set: answering an already-closed card raises rather than
        overwriting, so two surfaces racing produce one winner and one clear loser.

        The read and the write are inside ONE hold of the directory lock, which is
        an OS file lock and therefore holds across processes. That matters more
        than it reads: every successful answer routes through
        :meth:`_apply_card_recipe`, so a lost race is no longer a rewritten JSON
        file — it is the card's ACTION running twice (``run_now`` starting the
        same job N times). The loser leaves with ``DecisionError`` naming the
        winning answer.
        """
        with self._lock:
            card = self.get(card_id)
            if card is None:
                raise DecisionError(f"no such card: {card_id}")
            if card.status in CLOSED_STATUSES:
                raise DecisionError(
                    f"card {card_id} is already {card.status}"
                    + (f" (answer: {card.answer})" if card.answer else "")
                )
            picked = (choice or "").strip()
            # A credential card closes ONLY with the marker — never with free
            # text. The store's durable JSON is served over HTTP, rendered by
            # the popup, and copied into session transcripts; a value written
            # here would persist to all four despite to_dict_safe() scrubbing
            # at the boundaries. The value's only door is secure_prompt.py:
            # masked input -> vault, then this marker. (DC008)
            if (card.kind or "").strip().lower() == "credential":
                if picked != DecisionCard.CREDENTIAL_ANSWER:
                    raise DecisionError(
                        f"credential card {card_id} closes only with "
                        f"{DecisionCard.CREDENTIAL_ANSWER!r} — the value goes to "
                        "the vault via secure_prompt, never the card")
                # The marker alone is one constant string anybody can send, so
                # it never closes a credential card on its own: the vault door
                # attaches the receipt of what it stored. Verifying the
                # signature is the door's job (secure_prompt.verify_receipt);
                # the store refuses the receipt-less close outright.
                if not isinstance(receipt, dict):
                    raise DecisionError(
                        f"credential card {card_id} closes only with a vault "
                        "receipt — store the value through the masked prompt")
            if card.options:
                opt = card.option(picked)
                if opt is None:
                    valid = ", ".join(o.key for o in card.options)
                    raise DecisionError(
                        f"{picked!r} is not an option for {card_id} — pick: {valid}"
                    )
                picked = opt.key
                # A TERMINAL reply is free text typed at a session. It answers
                # only when it names this option (d-9vph, 2026-11-16).
                if (via or "").strip().lower() == "terminal" and (
                        reply_choice(note, card.options, card.id) != picked):
                    raise DecisionError(
                        f"a terminal reply must name an option of {card_id} "
                        f"({', '.join(o.key for o in card.options)}); free text "
                        "never answers a card")
            card.status = STATUS_ANSWERED
            card.answer = picked
            card.answer_note = note or None
            card.answered_at = time.time()
            card.answered_via = via
            card.answered_by = (str(answered_by).strip()[:200] or None) if answered_by else None
            card.answered_surface = (str(answered_surface or via or "").strip()[:40]
                                     or None)
            card.answer_receipt = _clean_receipt(answer_receipt)
            card.answer_attested = card.answer_receipt is not None
            if receipt is not None:
                # Written inside the SAME lock and the same _write as the answer
                # itself. A receipt recorded by a second read-modify-write could
                # be lost to a racing writer, leaving a closed credential card
                # with no evidence of where its value went — which is exactly
                # the state the receipt exists to make impossible.
                card.credential_receipt = dict(receipt)
            self._write(card)

        # Outside the lock, and BEFORE delivery: the action the owner picked is
        # the point of the answer, and it must not be conditional on `deliver`.
        # The terminal-reply hook answers with deliver=False, and a card raised
        # by a scheduler has no session to deliver to at all.
        self._apply_card_recipe(card)
        # Same transition, same reason: an ACTION card named a check, and the
        # answer is the moment to run it. An agent that asked the owner to
        # power-cycle a switch must be measuring again afterward, not re-asking.
        self._apply_action_check(card)
        self._sync_relay(card)

        if deliver:
            # Outside the lock: delivery touches a different tree and must never
            # hold up another session's raise.
            self.deliver_answer(card)
        return card

    def add_facts(self, card_id: str, facts: list[str]) -> DecisionCard:
        """Append measurements to a card, open or closed. Never touches status.

        A credential card is verified AFTER it closes (the value must be in the
        vault first), so this must work on an answered card — the facts are the
        post-landing proof and belong on the ask they prove.
        """
        clean = [str(f).strip() for f in facts if str(f).strip()]
        with self._lock:
            card = self.get(card_id)
            if card is None:
                raise DecisionError(f"no such card: {card_id}")
            if not clean:
                return card
            card.facts.extend(clean)
            self._write(card)
            return card

    def add_note(self, card_id: str, text: str, *, via: str = "cli") -> DecisionCard:
        """Append one note to a card, open or closed. Never touches status.

        The re-probe writes its measurement here (``via="reprobe"``) because a
        note is the one place every surface already renders: the window, the
        desk whisper, the phone cards and the terminal views. A fact alone would
        be visible only where the fact list is drawn.
        """
        body = " ".join(str(text or "").split())
        with self._lock:
            card = self.get(card_id)
            if card is None:
                raise DecisionError(f"no such card: {card_id}")
            if not body:
                return card
            card.notes.append(DecisionNote(text=body, via=via))
            self._write(card)
            return card

    def revise(self, card_id: str, *, title: Optional[str] = None,
               summary: Optional[str] = None, facts: Optional[list[str]] = None,
               urgency: Optional[str] = None,
               dedupe_key: Optional[str] = None) -> DecisionCard:
        """Rewrite what an OPEN card SAYS, keeping its id, options and status.

        For a producer that reports a rolling state (a sweep's latest cycle): it
        updates the one card the owner already has instead of raising a new card
        and withdrawing the old one, which re-notifies on every change.

        Only the text moves: ``title``, ``summary``, ``facts`` (replaced, not
        appended), ``urgency`` and ``dedupe_key``. Options and the default are
        frozen because an answer maps to an option key; a card whose choices
        changed is a different question and is raised as one. ``None`` leaves a
        field alone. A closed card raises :class:`CardClosedError` (its answer
        already stands; the caller raises a fresh card). A ``dedupe_key`` held by
        ANOTHER live card is refused, so a revise cannot make two cards one key.
        """
        with self._lock:
            card = self.get(card_id)
            if card is None:
                raise DecisionError(f"no such card: {card_id}")
            if not card.is_open:
                raise CardClosedError(
                    f"card {card_id} is {card.status}; raise a new card instead")
            if (card.kind or "").strip().lower() == "credential":
                raise DecisionError("a credential card cannot be revised")
            revised = DecisionCard.from_dict(card.to_dict())
            if title is not None:
                revised.title = str(title).strip()
            if summary is not None:
                revised.summary = str(summary).strip()
            if facts is not None:
                revised.facts = [str(f).strip() for f in facts if str(f).strip()]
            if urgency is not None:
                revised.urgency = str(urgency).strip().lower()
            if dedupe_key is not None:
                want = str(dedupe_key).strip()
                if want and want != card.dedupe_key:
                    holder = self.find_by_dedupe_key(want, live_only=True)
                    if holder is not None and holder.id != card.id:
                        raise DecisionError(
                            f"dedupe_key {want!r} is held by card {holder.id}")
                revised.dedupe_key = want
            self._validate(revised)
            self._write(revised)
        self._sync_relay(revised)
        return revised

    def set_ui(self, card_id: str, ui: Optional[dict[str, Any]],
               expect_hash: str) -> DecisionCard:
        """Attach (or with ``ui=None`` clear) an OPEN card's generated UI.

        Compare-and-set on :func:`adk.decisions.card_ui.card_hash`: the caller
        compiled ``ui`` against a card whose text hashed to ``expect_hash``; if the
        card was revised since, :class:`StaleCardUIError` is raised and nothing is
        written, so a slow generator can never pin old text onto a new question.
        The stored ``ui`` records that hash. Bindings are validated like any write.
        """
        from adk.decisions.card_ui import card_hash

        with self._lock:
            card = self.get(card_id)
            if card is None:
                raise DecisionError(f"no such card: {card_id}")
            if not card.is_open:
                raise CardClosedError(f"card {card_id} is {card.status}; its ui is final")
            if (card.kind or "").strip().lower() == "credential":
                raise DecisionError("a credential card cannot carry ui")
            current = card_hash(card)
            if current != (expect_hash or ""):
                raise StaleCardUIError(
                    f"card {card_id} changed since the ui was compiled "
                    f"(expected {str(expect_hash)[:12]}, now {current[:12]})")
            updated = DecisionCard.from_dict(card.to_dict())
            updated.ui = None if ui is None else {**dict(ui), "card_hash": current}
            self._validate(updated)
            self._write(updated)
        self._sync_relay(updated)
        return updated

    def _register_steer_waiter(self, card_id: str, src: DecisionSource) -> None:
        """Record a joined session in the steerback waiters file (lock held).

        ``card.waiters`` is what a surface SHOWS ("2 sessions waiting"); the
        waiters file is what delivery READS (live tier, mailbox, or resume of an
        ended session). Both are written so a join is never shown but undelivered.
        A failure here is said, never fatal: ``deliver_answer`` falls back to
        ``card.waiters`` when no waiters file exists.
        """
        try:
            from adk.decisions import steerback

            # deliver_waiters adds the card's raiser itself; only the joiner
            # is recorded here.
            steerback.register_waiter(self, card_id, {
                "session_id": src.session_id, "agent": src.agent, "cwd": src.cwd,
                "session_pid": src.session_pid, "waiter_pid": 0, "waiting_until": 0,
            })
        except Exception as exc:  # noqa: BLE001 - a raise must survive this
            print(f"[decisions] could not record waiter {src.session_id[:12]} on "
                  f"{card_id}: {exc.__class__.__name__}: {exc}", file=sys.stderr)

    def add_waiters(self, card_id: str, sources: Iterable[Any]) -> DecisionCard:
        """Add sessions that wait on this card's answer (open cards only).

        Each source is a :class:`DecisionSource` or its dict; one with no
        session id, or a session already waiting, is skipped.
        """
        with self._lock:
            card = self.get(card_id)
            if card is None:
                raise DecisionError(f"no such card: {card_id}")
            if not card.is_open:
                return card
            known = {card.source.session_id} | {w.session_id for w in card.waiters}
            added = False
            for raw in sources:
                src = raw if isinstance(raw, DecisionSource) else (
                    DecisionSource.from_dict(raw) if isinstance(raw, dict) else None)
                if src is None or not src.session_id or src.session_id in known:
                    continue
                known.add(src.session_id)
                card.waiters.append(src)
                self._register_steer_waiter(card.id, src)
                added = True
            if added:
                self._write(card)
            return card

    def cancel(self, card_id: str, *, note: str = "",
               by: Optional[str] = None, via: str = "agent") -> DecisionCard:
        """Withdraw a card the agent no longer needs answered.

        This matters more than it looks: an agent that resolves a question on its
        own and leaves the card open trains the owner to ignore cards.

        ``by`` is the cancelling session. Only the RAISER (``by`` equal to the
        card's ``source.session_id``) may withdraw without a reason; anyone else
        -- another session, a sweep, a caller that does not say who it is -- must
        give a non-empty ``note`` or :class:`CancelNoteRequiredError` is raised.
        Measured 2026-10-14: 13 CI cards cancelled with no reason, so the owner
        could not tell "fixed" from "lost".

        ``via`` is recorded as ``answered_via``. :data:`CANCEL_VIA_OWNER` marks an
        owner dismissal, which keeps the card's dedupe key held; any other value
        releases it for a later raise.
        """
        reason = (note or "").strip()
        with self._lock:
            card = self.get(card_id)
            if card is None:
                raise DecisionError(f"no such card: {card_id}")
            if card.status in CLOSED_STATUSES:
                return card
            raiser = card.source.session_id
            if not reason and not (by and raiser and by == raiser):
                raise CancelNoteRequiredError(
                    f"card {card_id} was raised by another session; say why it is "
                    "withdrawn (a non-empty note)")
            card.status = STATUS_CANCELLED
            card.answer_note = reason or self.SILENT_CANCEL_NOTE
            card.answered_at = time.time()
            card.answered_via = (via or "agent").strip()[:40] or "agent"
            self._write(card)
        self._sync_relay(card)
        return card

    #: The note a raiser's cancel with no reason leaves. :meth:`reconcile` replaces it.
    SILENT_CANCEL_NOTE = "withdrawn by the agent that raised it"

    def reconcile(self, prefix: str, reason: str, *, by: str = "") -> dict[str, list[str]]:
        """Close out every card whose dedupe key starts with ``prefix``, audited.

        OPEN cards are cancelled with ``reason``; already-CANCELLED cards get
        ``reason`` as their note when they were closed silently. Each touched card
        records a ``reconcile`` note naming ``by``. Idempotent: a card already
        carrying this exact reconcile note is left alone. Answered and expired
        cards are history and are never rewritten.
        Returns ``{"cancelled": [...], "renoted": [...]}``.
        """
        want, why = (prefix or "").strip(), (reason or "").strip()
        if not want:
            raise DecisionError("reconcile needs a dedupe-key prefix")
        if not why:
            raise CancelNoteRequiredError("reconcile needs a reason")
        who = (by or "").strip() or "unknown caller"
        text = f"reconciled by {who}: {why}"
        out: dict[str, list[str]] = {"cancelled": [], "renoted": []}
        with self._lock:
            for target, st in self._scan():
                card = self._read_file(target, st)
                if card is None or not card.dedupe_key.startswith(want):
                    continue
                if any(n.via == "reconcile" and n.text == text for n in card.notes):
                    continue
                if card.is_open:
                    self.cancel(card.id, note=why, by=by or None)
                    fresh = self.get(card.id)
                    if fresh is None:
                        continue
                    fresh.notes.append(DecisionNote(text=text, via="reconcile"))
                    self._write(fresh)
                    out["cancelled"].append(card.id)
                elif card.status == STATUS_CANCELLED:
                    if (card.answer_note or "").strip() in ("", self.SILENT_CANCEL_NOTE):
                        card.answer_note = why
                    card.notes.append(DecisionNote(text=text, via="reconcile"))
                    self._write(card)
                    out["renoted"].append(card.id)
        return out

    def resolve(self, card_id: str, *, note: str = "",
                receipt: Optional[dict[str, Any]] = None) -> DecisionCard:
        """Close a card the raising agent has fulfilled itself: a promise KEPT,
        or a `blocked` card whose blocker went away.

        The CLI verb `awask resolve` shipped calling this method before it
        existed (measured 2026-09-21: `'DecisionStore' object has no attribute
        'resolve'`), so every kept promise had to be left open or `cancel`led --
        and a cancelled promise reads as WITHDRAWN, the opposite of kept. It
        closes as ANSWERED with the answer "kept": the one closed status that
        means success, and the one the promise sweep (which judges only open,
        overdue promises) will never breach. Idempotent on an already-closed
        card, like `cancel`, so a resolve racing a sweep has one clear winner.
        """
        with self._lock:
            card = self.get(card_id)
            if card is None:
                raise DecisionError(f"no such card: {card_id}")
            if card.status in CLOSED_STATUSES:
                return card
            card.status = STATUS_ANSWERED
            card.answer = "kept"
            card.answer_note = note or "resolved by the agent that raised it"
            card.answered_at = time.time()
            card.answered_via = "agent"
            if receipt is not None:
                # Same lock, same write: a credential card resolved because its
                # secret is already in the vault keeps the presence receipt.
                card.credential_receipt = dict(receipt)
            self._write(card)
        self._sync_relay(card)
        return card

    def steer(self, card_id: str, text: str, *, via: str = "popup") -> DecisionCard:
        """Send the owner's OWN words to the raising session, card still open.

        This is the half the first version did not have, and its absence is the
        loudest complaint the feature got: the only control on a card was a
        button, so "none of those, do X instead" had nowhere to go and the owner
        had to walk to the terminal — the journey the card exists to remove.

        Steering deliberately does NOT close the card. A typed sentence is
        guidance, not a verdict; swallowing the decision on the first note would
        silently drop the question the agent is actually blocked on.
        """
        body = (text or "").strip()
        if not body:
            raise DecisionError("a steer with no text steers nothing")
        with self._lock:
            card = self.get(card_id)
            if card is None:
                raise DecisionError(f"no such card: {card_id}")
            note = DecisionNote(text=body, via=via)
            card.notes.append(note)
            self._write(card)

        delivered_live, _how = self.deliver_steer(card, body)
        if delivered_live:
            with self._lock:
                fresh = self.get(card_id)
                if fresh is not None and fresh.notes:
                    fresh.notes[-1].delivered_live = True
                    self._write(fresh)
                    card = fresh
        return card

    def deliver_steer(self, card: DecisionCard, text: str) -> tuple[bool, str]:
        """Push a free-text steer at the raising session. ``(reached_it_live, how)``.

        The mailbox write always happens — it is the only channel that survives
        the session being mid-turn, asleep, or between prompts. The live tiers
        are attempted first and reported separately, because "queued for the
        next prompt" and "the agent has it now" are different facts and only the
        second one actually interrupts.
        """
        session = card.source.session_id
        live, how = False, "mailbox only"
        if session:
            try:
                from adk.decisions import steerback

                live, how = steerback.deliver(card, text)
            except ImportError as exc:  # pragma: no cover - packaging accident
                how = f"live steering unavailable: {exc}"
        self._write_mailbox(
            card,
            suffix="steer",
            lines=[
                f"# Owner steered you mid-card {card.id}",
                "",
                f"**{card.title}**",
                "",
                "The owner typed this at the decision card. Treat it as an "
                "instruction from them, and do not re-ask what it already answers.",
                "",
                "> " + "\n> ".join(text.splitlines()),
                "",
                f"_(card {card.id} is still OPEN — answer it or cancel it once you "
                f"have acted on this.)_",
                "",
            ],
        )
        return live, how

    def _write_mailbox(
        self, card: DecisionCard, *, suffix: str, lines: list[str]
    ) -> Optional[Path]:
        """Drop one CARD file into the raising session's steering mailbox.

        All of the writing is :func:`write_steer`; the only things this adds are
        the card's identity and OWNER authority — a card file is the owner
        speaking, which is what earns it the instruction-shaped preamble on the
        way in.

        🚩 The ``suffix`` values ("answer", "steer") are load-bearing beyond the
        filename: the drain hook treats a HEADERLESS file whose name ends in one
        of them as owner-authored, for back-compat with the card files written
        before the header existed. Renaming one would silently demote every card
        file already sitting in a mailbox to peer authority.
        """
        return write_steer(
            card.source.session_id,
            lines,
            suffix=suffix,
            sender="the owner",
            authority="owner",
            origin_id=card.id,
            kind="decision_card",
        )

    def deliver_answer(self, card: DecisionCard) -> Optional[Path]:
        """Write the answer into the raising session's steering mailbox, and into
        the mailbox of every further session in ``card.waiters``.

        Returns the raiser's mailbox file (or the first waiter's when the raiser
        has none), or None when no session is named at all (a card raised by a
        script rather than a session — nothing to steer).

        The mailbox is the only path into an interactive Claude Code tab: its TUI
        has no IPC, but its UserPromptSubmit/Stop hooks read this directory. Without
        this step a card is a survey, not a control.

        A card with recorded WAITERS (``ask_credential``) is delivered to every
        one of them instead -- including a waiter whose session has ended, which
        is resumed rather than left a mailbox nobody reads (steerback).
        """
        try:
            from adk.decisions import steerback

            if steerback.load_waiters(self, card.id):
                steerback.deliver_waiters(self, card)
                # The waiters file records where each delivery went; truthy so
                # callers do not report "this card names no session".
                return steerback.waiters_file(self, card.id)
        except Exception as exc:  # noqa: BLE001 - the answer is already on disk
            # Fall through to the single-session mailbox: a degraded delivery
            # beats none, and the reason is said rather than swallowed.
            print(f"[decisions] waiter delivery for {card.id} failed "
                  f"({exc.__class__.__name__}: {exc}); mailbox only", file=sys.stderr)
        # No waiters file: the raiser, then every session on ``card.waiters``
        # (a credential ask another session joined through create()).
        first = self._deliver_answer_to(card)
        seen = {card.source.session_id}
        for waiter in card.waiters:
            if not waiter.session_id or waiter.session_id in seen:
                continue
            seen.add(waiter.session_id)
            # A shallow copy with the waiter as the source: the mailbox and the
            # live tiers both route on ``card.source``, and the stored card must
            # keep naming its raiser.
            written = self._deliver_answer_to(_with_source(card, waiter))
            first = first or written
        return first

    def _deliver_answer_to(self, card: DecisionCard) -> Optional[Path]:
        """Deliver ``card``'s answer to the one session ``card.source`` names."""
        chosen = card.option(card.answer or "")
        lines = [
            f"# Owner answered decision card {card.id}",
            "",
            f"**{card.title}**",
            "",
            f"- Answer: `{card.answer}`" + (f" — {chosen.label}" if chosen else ""),
            f"- Answered via: {card.answered_via or 'unknown'}",
        ]
        if chosen and chosen.consequence:
            lines.append(f"- Consequence acknowledged: {chosen.consequence}")
        if card.answer_note:
            lines.append(f"- Owner note: {card.answer_note}")
        for note in card.notes:
            # Notes typed before the click are part of the answer, not history.
            # Dropping them here would lose the owner's actual instruction and
            # keep only which button it arrived with.
            lines.append(f"- Owner also said: {note.text}")
        lines += ["", "Proceed on this answer. Do not re-ask.", ""]
        written = self._write_mailbox(card, suffix="answer", lines=lines)
        if written is None:
            return None
        # Live tiers are best-effort and never gate the mailbox write: a daemon
        # that is down must not lose the answer.
        try:
            from adk.decisions import steerback

            landed, _how = steerback.deliver(card, "\n".join(lines[3:]))
            if landed:
                # Owner, 2026-10-04: answers "don't properly coordinate into my
                # terminal". A live tier already put the answer IN the session;
                # leaving the mailbox file pending made the next drain inject it
                # a SECOND time. Archive it exactly as a drain would.
                written = _archive_delivered(written)
        except ImportError as exc:  # pragma: no cover - packaging accident
            import sys as _sys

            # The answer is already durable in the mailbox, so this is a
            # downgrade rather than a loss — but a silent downgrade is how
            # "the agent reacts instantly" quietly becomes "at the next prompt".
            _sys.stderr.write(f"[decision-card] live steering unavailable: {exc}\n")
        return written

    # ── housekeeping ──────────────────────────────────────────────────────────

    def sweep(self, *, keep_closed_seconds: float = 7 * 24 * 3600,
              archive: Optional[Path] = None) -> int:
        """Delete closed cards older than the retention window. Returns the count.

        Open cards are NEVER swept regardless of age — an unanswered question does
        not stop mattering because it got old, and silently deleting one would make
        the store lie about what is pending.

        **One undeletable file must not end the sweep.** Measured 2026-09-18: a
        card held open by a reader raised ``PermissionError`` [WinError 32] out of
        ``unlink``, the sweep aborted on the 1,155th of 2,772 closed cards, and
        the store stayed 1,634 files deep — so every reader then walked all of
        them and the sweep failed the same way on the next run. A busy file is
        counted in :attr:`last_sweep_busy` and retried next time; anything that is
        NOT a transient busy/permission error still raises, because a sweep that
        swallowed every OSError would be indistinguishable from one that ran.

        With ``archive`` (a directory) each swept card is first appended to
        ``<archive>/cards-YYYY-MM.zip`` and only removed once the zip holds it, so
        an unattended sweep keeps the owner's answer history and stays reversible
        (``unzip`` puts a card back). The zip is read back before the unlink.
        """
        import zipfile

        self.quarantine_corrupt()
        self.sweep_stale_tmp()
        removed = 0
        busy = 0
        cutoff = time.time() - keep_closed_seconds
        for target, st in self._scan():
            card = self._read_file(target, st)
            if card is None:
                continue
            if card.status in CLOSED_STATUSES and (card.answered_at or card.created_at) < cutoff:
                if archive is not None:
                    closed_at = card.answered_at or card.created_at
                    month = time.strftime("%Y-%m", time.gmtime(closed_at))
                    bundle = Path(archive) / f"cards-{month}.zip"
                    try:
                        bundle.parent.mkdir(parents=True, exist_ok=True)
                        data = target.read_bytes()
                        with zipfile.ZipFile(bundle, "a", zipfile.ZIP_DEFLATED) as zf:
                            if target.name not in zf.namelist():
                                zf.writestr(target.name, data)
                        with zipfile.ZipFile(bundle) as zf:
                            if zf.read(target.name) != data:
                                raise DecisionError(f"archive mismatch for {target.name}")
                    except (OSError, zipfile.BadZipFile) as exc:
                        raise DecisionError(
                            f"could not archive {target} into {bundle}: {exc}") from exc
                try:
                    target.unlink()
                    removed += 1
                except PermissionError:
                    # Held open by a reader (the cockpit, a toast, the popup).
                    # It is still closed and still old; the next sweep gets it.
                    busy += 1
                except FileNotFoundError:
                    # A concurrent sweep won the race. Not this sweep's removal,
                    # and not an error either.
                    continue
                except OSError as exc:  # pragma: no cover - platform-specific
                    self.last_sweep_busy = busy
                    raise DecisionError(f"could not sweep {target}: {exc}") from exc
        self.last_sweep_busy = busy
        return removed


_STORE: Optional[DecisionStore] = None
_STORE_LOCK = threading.Lock()


def get_store() -> DecisionStore:
    """Process-wide store singleton (rebinds automatically if AITHER_DECISIONS_DIR changes)."""
    global _STORE
    target = decisions_dir()
    with _STORE_LOCK:
        if _STORE is None or _STORE.path != target:
            _STORE = DecisionStore(target)
        return _STORE
