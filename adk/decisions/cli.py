"""``adk decide`` — raise, list, and answer decision cards.

Usable three ways, and all three matter:

* an **agent** raises a card (``ask``) and keeps working, or blocks on it (``--wait``);
* the **owner** answers from any terminal (``list`` / ``show`` / ``answer``);
* a **hook or daemon** drives it as a library, or shells out with ``--json``.

Exit codes are part of the contract: ``0`` success, ``1`` a real failure, ``2`` the
command could not run at all (bad arguments, unreadable store). A command that
cannot reach a verdict never exits 0 — silence is not a pass.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Optional, Sequence

from adk.decisions.delivery import deliver_on_raise as notify
from adk.decisions.render import (
    colour_enabled,
    print_card,
    render_card,
    render_markdown,
    render_row,
    render_summary,
)
from adk.decisions.store import (
    CLOSED_STATUSES,
    STATUS_OPEN,
    DecisionCard,
    DecisionError,
    DecisionOption,
    DecisionSource,
    DecisionStore,
)

_DURATION_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([smhd]?)\s*$", re.IGNORECASE)
_UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400, "": 60}


def parse_duration(text: str) -> float:
    """``90s`` / ``30m`` / ``2h`` / ``1d`` → seconds. A bare number means minutes."""
    match = _DURATION_RE.match(text or "")
    if not match:
        raise ValueError(f"not a duration: {text!r} (use 90s, 30m, 2h, 1d)")
    return float(match.group(1)) * _UNITS[match.group(2).lower()]


def _parse_action_check(name: str, on: str) -> Optional[dict]:
    """``--check ID --check-on a,b`` → the card's ``action_check`` spec, or None.

    Only the NAME is stored. The registry that turns a name into a probe is the
    operator's file, so a card can never carry a command.
    """
    check = (name or "").strip()
    if not check:
        return None
    keys = [k.strip() for k in (on or "").split(",") if k.strip()]
    spec: dict = {"name": check}
    if keys:
        spec["on"] = keys
    return spec


def parse_option(spec: str) -> DecisionOption:
    """``key|Label|consequence`` → an option. ``:`` is still accepted.

    The pipe is the preferred separator because the colon form silently mangles
    any option whose text contains a Windows path: ``repoint|...to C:\\Aither...``
    split on ``:`` puts ``C`` at the end of the label and the drive's tail at the
    start of the consequence. It produced a card that rendered as nonsense while
    reporting success, which is the exact class of failure these cards exist to
    surface. Pipe wins when present; otherwise the colon form is used unchanged so
    existing callers keep working.
    """
    raw = spec or ""
    separator = "|" if "|" in raw else ":"
    parts = raw.split(separator, 2)
    key = parts[0].strip()
    if not key:
        raise ValueError(f"option needs a key: {spec!r} (use key|Label|consequence)")
    return DecisionOption(
        key=key,
        label=(parts[1].strip() if len(parts) > 1 else key),
        consequence=(parts[2].strip() if len(parts) > 2 else ""),
    )


#: DETACHED_PROCESS | CREATE_NO_WINDOW.
_CREATE_NO_WINDOW = 0x08000000


def _git_branch(cwd: str) -> str:
    # CREATE_NO_WINDOW is not cosmetic here. A card raised by the Stop hook runs
    # in a DETACHED process, which has NO console — so when it spawns a console
    # program without this flag, Windows allocates a NEW console for the child
    # and a window flashes on the owner's desktop. Every single card raise did
    # that, on a machine where the whole point of the flag is quality gate 1t
    # (STW001: a console on the interactive desktop TAKES FOCUS and eats
    # keystrokes). Found while auditing a report of terminal-window spam.
    extra: dict = {"creationflags": _CREATE_NO_WINDOW} if os.name == "nt" else {}
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            cwd=cwd or None, capture_output=True, text=True, timeout=5,
            encoding="utf-8", errors="replace", **extra,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return proc.stdout.strip() if proc.returncode == 0 else ""


def _detect_session_id(explicit: str = "") -> str:
    """Best guess at the raising session, so the answer can be routed back.

    Claude Code exports ``CLAUDE_SESSION_ID`` to hooks; adk sets
    ``AITHER_SESSION_ID``. With neither, the card is still raised — it just has no
    return path, which the card itself makes visible rather than pretending.
    """
    candidates = (
        explicit,
        os.getenv("AITHER_SESSION_ID", ""),
        os.getenv("CLAUDE_SESSION_ID", ""),
        os.getenv("CLAUDE_CODE_SESSION_ID", ""),
    )
    for candidate in candidates:
        value = (candidate or "").strip()
        if value:
            return value
    return ""


def _detect_transcript(explicit: str = "", session_id: str = "") -> str:
    """Find the raising session's transcript when the caller did not pass one.

    The Stop hook passes ``--transcript`` because it receives the path in its
    payload — but every OTHER raiser (the skill's ``adk decide ask``, agents,
    the daemon) leaves it empty, and the card's "what this session was doing"
    panel then reads "no transcript anchored". Claude Code names its transcripts
    ``~/.claude/projects/<encoded-cwd>/<session-id>.jsonl``; given a session id
    and cwd we can locate the newest one. Returns "" when nothing plausibly
    matches — the panel then reports the absence honestly rather than guessing.
    """
    if explicit.strip():
        return explicit.strip()
    sid = (session_id or _detect_session_id()).strip()
    if not sid:
        return ""
    config_dir = os.getenv("CLAUDE_CONFIG_DIR")
    root = Path(config_dir) if config_dir else Path.home() / ".claude"
    projects = root / "projects"
    if not projects.is_dir():
        return ""
    # The transcript lives under the ENCODED project dir; we do not need the
    # exact encoding to find it — the session id is unique across the tree.
    candidates = sorted(
        projects.glob(f"*/{sid}.jsonl"),
        key=lambda p: p.stat().st_mtime if p.exists() else 0.0,
        reverse=True,
    )
    return str(candidates[0]) if candidates else ""


def _resolve_session_pid(explicit: int = 0) -> int:
    """The long-lived process whose terminal this card is about.

    The card's terminal controls act on this pid, and it must be one that is
    still alive when the owner finally clicks — which is why it is resolved HERE,
    at raise time, and why a caller that knows better (a hook, whose own
    interpreter exits in milliseconds) passes it explicitly. Walking up from a
    dead pid finds nothing, so a lazily-resolved pid would leave every
    hook-raised card with a terminal it could never locate.
    """
    if explicit:
        return int(explicit)
    try:
        from adk.decisions import winproc

        return winproc.resolve_owner_pid(os.getpid())
    except (ImportError, OSError):
        # Losing the pid costs the terminal buttons, never the card.
        return os.getpid()


# ── commands ────────────────────────────────────────────────────────────────────


def _cmd_ask_card_recipe(args: argparse.Namespace, store: DecisionStore) -> int:
    """`ask --card-recipe ID --var k=v ...`: raise the card a recipe describes.

    A producer (a scheduler, a watchdog) calls this on EVERY failing pass, so the
    store's dedupe key is what keeps a streak at one card; the output says which
    happened (``deduped``) so the producer can tell "raised" from "already asked".
    A recipe card carries its own options, default and kind, so the flags that
    would build a different card are refused rather than silently ignored.
    """
    clashes = [flag for flag, used in (
        ("--option", bool(args.option)),
        ("--credential", bool(args.credential)),
        ("--recipe", bool((getattr(args, "recipe", "") or "").strip())),
    ) if used]
    if clashes:
        print(f"--card-recipe cannot be combined with {', '.join(clashes)}", file=sys.stderr)
        return 2
    variables: dict[str, str] = {}
    for spec in args.var or []:
        name, sep, value = spec.partition("=")
        if not sep or not name.strip():
            print(f"--var {spec!r} must be NAME=VALUE", file=sys.stderr)
            return 2
        variables[name.strip()] = value
    from adk.decisions.card_recipes import CardRecipeError, build_card

    try:
        card = build_card(args.card_recipe.strip(), variables)
    except CardRecipeError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    if (getattr(args, "subject", "") or "").strip():
        card.subject = args.subject.strip()
    try:
        created = store.create(card)
    except DecisionError as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2
    # create() returns the card it wrote, or the one that already answers this
    # dedupe key -- a different object, and no notification is owed for it.
    deduped = created is not card
    describe = ""
    if not deduped:
        want_popup = bool(getattr(args, "popup", False))
        describe = (
            notify(created, store, popup=True) if want_popup else notify(created, store)
        ).describe()
    if args.json:
        print(json.dumps({
            "id": created.id,
            "status": created.status,
            "deduped": deduped,
            "notify": describe,
            "card": created.to_dict(),
        }, indent=2))
    else:
        print_card(created)
        if not args.quiet:
            print(f"  {'deduped: already asked' if deduped else describe}", file=sys.stderr)
    return 0


def cmd_ask(args: argparse.Namespace, store: DecisionStore) -> int:
    if (getattr(args, "card_recipe", "") or "").strip():
        return _cmd_ask_card_recipe(args, store)
    options = [parse_option(spec) for spec in (args.option or [])]
    if args.recommend:
        wanted = args.recommend.strip().lower()
        matched = False
        for opt in options:
            if opt.key.lower() == wanted:
                opt.recommended = True
                matched = True
        if not matched:
            print(f"--recommend {args.recommend!r} is not one of the options", file=sys.stderr)
            return 2

    default_key = args.default or ""
    if not default_key and options:
        # An explicit recommendation is a usable default; falling back to it beats
        # refusing the card, but a silent guess would not — so it is stated.
        recommended = next((o.key for o in options if o.recommended), "")
        default_key = recommended or options[0].key
        if not args.quiet:
            print(f"note: no --default given; using {default_key!r}", file=sys.stderr)

    deadline: Optional[float] = None
    if args.deadline:
        try:
            deadline = time.time() + parse_duration(args.deadline)
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 2

    kind = args.kind
    recipe_id = (getattr(args, "recipe", "") or "").strip()
    recipe: dict = {}
    if recipe_id:
        # A recipe IS a credential ask: it fills what the caller left blank and
        # renders the provider steps + permission table onto the card, so the
        # owner reads data, not something typed from memory.
        from adk.decisions.recipes import RecipeError, get_recipe, render_detail, render_summary

        try:
            recipe = get_recipe(recipe_id)
        except RecipeError as exc:
            print(str(exc), file=sys.stderr)
            return 2
        args.credential = True
        args.title = (args.title or "").strip() or str(recipe.get("title") or "")
        args.secret_name = (args.secret_name or "").strip() or str(recipe.get("vault_name") or "")
        args.credential_format = args.credential_format or str(recipe.get("format") or "api_key")
        args.credential_description = ((args.credential_description or "").strip()
                                       or str(recipe.get("why") or "").strip())
        args.summary = (args.summary or "").strip() or render_summary(recipe)
        rendered = render_detail(recipe)
        args.detail = "\n\n".join(p for p in ((args.detail or "").strip(), rendered) if p)
    if not (args.title or "").strip():
        print("a title is required (or --recipe <id>, which supplies one)", file=sys.stderr)
        return 2
    if args.credential:
        if not (args.secret_name or "").strip():
            print("--credential requires --secret-name VAULT_KEY", file=sys.stderr)
            return 2
        if not (args.credential_description or "").strip():
            print("--credential requires --credential-description (shown to the owner)",
                  file=sys.stderr)
            return 2
        args.credential_format = args.credential_format or "api_key"
        kind = "credential"
        override = (getattr(args, "lane_override", "") or "").strip()
        if not override:
            # A known lane needs no new secret (mirroring a model is `awrtifact
            # mirror` on the gh login): say so and raise NOTHING.
            from adk.decisions.agent_tools import lane_instead

            lane = lane_instead(args.secret_name.strip(), " ".join(
                (args.secret_name, args.title or "", args.credential_description or "")))
            if lane is not None:
                if args.json:
                    print(json.dumps(lane, indent=2))
                else:
                    print(f"no card raised -- lane {lane['lane']}: {lane['guidance']}",
                          file=sys.stderr)
                return 3
        else:
            args.fact = list(args.fact or []) + [
                f"a no-secret lane matched and was declined: {override}"[:240]]
    elif args.secret_name:
        print("--secret-name requires --credential", file=sys.stderr)
        return 2

    cwd = args.cwd or os.getcwd()
    session_pid = _resolve_session_pid(args.session_pid)
    session_id = _detect_session_id(args.session)
    card = DecisionCard(
        id="",
        title=args.title.strip(),
        summary=(args.summary or "").strip(),
        detail=(args.detail or "").strip(),
        kind=kind,
        urgency=args.urgency,
        options=options,
        default_key=default_key,
        facts=[f for f in (args.fact or []) if f.strip()],
        source=DecisionSource(
            session_id=session_id,
            agent=args.agent or os.getenv("AITHER_AGENT_NAME", "") or "claude-code",
            cwd=cwd,
            branch=args.branch or _git_branch(cwd),
            session_pid=session_pid,
            transcript=_detect_transcript(args.transcript or "", session_id),
        ),
        deadline=deadline,
        secret_name=(args.secret_name or "").strip() if args.credential else None,
        credential_format=args.credential_format if args.credential else None,
        credential_scope=args.credential_scope if args.credential else None,
        credential_description=((args.credential_description or "").strip()
                                if args.credential else None),
        credential_recipe=(recipe_id or None) if args.credential else None,
        subject=(getattr(args, "subject", "") or "").strip(),
        action_check=_parse_action_check(getattr(args, "check", "") or "",
                                         getattr(args, "check_on", "") or ""),
    )

    try:
        # --wait means this session is BLOCKED on the answer: a credential ask
        # from a blocked session defaults to high urgency in the store.
        built = card
        card = store.create(card, blocking=bool(args.wait))
        joined = card is not built
    except DecisionError as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2

    want_popup = bool(getattr(args, "popup", False))
    result = notify(card, store, popup=True) if want_popup else notify(card, store)

    # ONE command, ONE surface, and never a Python window. The desk Inbox hosts
    # the masked field (its CredentialRow pipes the value through the host
    # script's stdin door into the vault, which answers the card), so the raising
    # session learns the outcome through the ordinary answer mailbox. With the
    # desk down it is STARTED with its own launcher; failing that the remote
    # surfaces carry the card (owner, 2026-10-28: "not one-off Python scripts").
    # An agent that hand-launches a prompt beside the card, or polls the vault
    # for a change, is re-creating the failure this removes.
    prompt_line = ""
    unseen = False
    if kind == "credential":
        if joined:
            # Another session already asked for this secret family: this
            # session now WAITS on that card. A second surface for one secret
            # is the duplicate the dedupe exists to remove.
            prompt_line = (f"joined the open ask {card.id} for this secret; the answer "
                           f"reaches this session too")
        elif args.no_prompt:
            prompt_line = (f"no surface opened (--no-prompt); it is in the desk Inbox "
                           f"while awdesk runs (or: awask answer {card.id})")
        else:
            from adk.decisions.secure_prompt import open_credential_surface

            shown = open_credential_surface(card, notified=result)
            unseen = not shown.shown
            prompt_line = (f"{shown.surface}: {shown.detail}" if shown.shown
                           else f"NO SURFACE for {card.id}: {shown.detail}")
        # stderr on purpose: --json owns stdout, and the line must still reach
        # a human reading the terminal.
        print(f"  {prompt_line}", file=sys.stderr)

    if args.json:
        print(json.dumps({
            "id": card.id,
            "status": card.status,
            "notify": result.describe(),
            "prompt": prompt_line,
            "card": card.to_dict(),
        }, indent=2))
    else:
        print_card(card)
        if not args.quiet:
            print(f"  {result.describe()}", file=sys.stderr)

    if unseen:
        # Loud: the card is recorded and open, but nothing can show its field.
        return 1
    if args.wait:
        return _wait_for_answer(card.id, store, timeout=args.wait, as_json=args.json)
    return 0


def _wait_for_answer(
    card_id: str, store: DecisionStore, *, timeout: str, as_json: bool
) -> int:
    """Block until the card closes. Returns 0 answered, 1 timed out."""
    try:
        limit = parse_duration(timeout)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    deadline = time.time() + limit
    while time.time() < deadline:
        card = store.get(card_id)
        if card is None:
            print(f"card {card_id} disappeared while waiting", file=sys.stderr)
            return 1
        if card.status in CLOSED_STATUSES:
            if as_json:
                print(json.dumps({"id": card.id, "status": card.status,
                                  "answer": card.answer, "note": card.answer_note}, indent=2))
            else:
                print(f"\n{card.id} {card.status}: {card.answer or '(none)'}")
                if card.answer_note:
                    print(f"  note: {card.answer_note}")
            return 0
        time.sleep(1.0)
    print(f"still unanswered after {timeout}", file=sys.stderr)
    return 1


def cmd_wait(args: argparse.Namespace, store: DecisionStore) -> int:
    """Block until an existing decision card closes, then print its answer."""
    return _wait_for_answer(
        args.id, store, timeout=args.timeout or "30m", as_json=bool(args.json)
    )


def cmd_list(args: argparse.Namespace, store: DecisionStore) -> int:
    status = None if args.all else STATUS_OPEN
    cards = store.list(status=status, session_id=args.session or "",
                       order=getattr(args, "order", "age") or "age")
    if getattr(args, "group", False):
        return _print_grouped(cards, as_json=args.json)
    if args.json:
        print(json.dumps([c.to_dict() for c in cards], indent=2))
        return 0
    if not cards:
        print("no decisions waiting" if not args.all else "no decision cards")
        return 0
    colour = colour_enabled(sys.stdout)
    for card in cards:
        print(render_row(card, colour=colour))
    if not args.all:
        print()
        print(f"  {render_summary(cards)}")
        print("  answer with:  adk decide answer <id> <option>")
    return 0


def _print_grouped(cards: list[DecisionCard], *, as_json: bool = False) -> int:
    """``list --group``: the SAME "needs you / older" split the window shows."""
    from adk.decisions import store as _store
    from adk.decisions import triage as _triage

    view = _triage.stale_view(cards)
    if as_json:
        print(json.dumps({
            "needs_you": [c.to_dict() for c in view["needs_you"]],
            "needs_you_total": view["needs_you_total"],
            "needs_you_more": view["needs_you_more"],
            "older": [c.to_dict() for c in view["older"]],
            "older_count": view["older_count"],
            "total_open": view["total_open"],
        }, indent=2))
        return 0
    colour = colour_enabled(sys.stdout)
    if not view["total_open"]:
        print("no decisions waiting")
        return 0
    print(f"Needs you ({view['needs_you_total']})")
    for card in view["needs_you"]:
        print("  " + render_row(card, colour=colour))
    if view["needs_you_more"]:
        print(f"  ... {view['needs_you_more']} more "
              f"(adk decide list --all --order queue)")
    days = _store.stale_after_seconds() / 86400
    print()
    print(f"Older than {days:g} days ({view['older_count']}, collapsed)")
    for card in view["older"]:
        print("  " + render_row(card, colour=colour))
    if view["older_count"]:
        print("  dismiss with:  adk decide sweep --stale --apply")
    return 0


def cmd_show(args: argparse.Namespace, store: DecisionStore) -> int:
    try:
        card = store.get(args.id)
    except DecisionError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    if card is None:
        print(f"no such card: {args.id}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(card.to_dict(), indent=2))
    elif args.markdown:
        print(render_markdown(card))
    else:
        print_card(card)
    return 0


def cmd_answer(args: argparse.Namespace, store: DecisionStore) -> int:
    pre = store.get(args.id)
    if pre is not None and (pre.kind or "").strip().lower() == "credential":
        if args.choice:
            print("credential cards take the value via the masked prompt only "
                  "— no positional choice", file=sys.stderr)
            return 2
        from adk.decisions.secure_prompt import capture_credential
        try:
            return capture_credential(args.id, store)
        except DecisionError as exc:
            print(str(exc), file=sys.stderr)
            return 1
    try:
        # deliver=False — delivered explicitly below so the path can be shown.
        card = store.answer(args.id, args.choice, note=args.note or "", via=args.via,
                            deliver=False)
    except DecisionError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    chosen = card.option(card.answer or "")
    label = f" ({chosen.label})" if chosen else ""
    print(f"{card.id} answered: {card.answer}{label}")
    box = store.deliver_answer(card)
    if box:
        print(f"delivered to session {card.source.session_id} → {box}")
    else:
        # Saying so is the point: an answer that reached nobody must not look
        # like one that did.
        print("no session on this card — nothing to steer; the answer is recorded only",
              file=sys.stderr)
    return 0


def cmd_credential_verify(args: argparse.Namespace, store: DecisionStore) -> int:
    """Run the card's recipe probe inside the fleet; record the proof as facts.

    Exit 0 every expectation and scope probe passed · 1 a value or scope
    failed (the token is live but not the one the recipe asked for) · 2 the
    probe could not run at all. The value is fetched from the vault INSIDE the
    container and never printed; only the recipe's ``record`` fields and each
    probe's pass/fail reach the card or this terminal.
    """
    from adk.decisions.recipes import RecipeError, verify_card

    try:
        code, facts = verify_card(args.id, store)
    except DecisionError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    except RecipeError as exc:
        print(f"could not verify: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps({"id": args.id, "exit": code, "facts": facts}, indent=2))
    else:
        for line in facts:
            print(line)
        if code == 0 and facts and "no probe" in facts[0]:
            print("no probe for this recipe")
    return code


def cmd_steer(args: argparse.Namespace, store: DecisionStore) -> int:
    """Send the owner's own words to the raising session; the card stays open."""
    text = " ".join(args.text).strip()
    try:
        card = store.steer(args.id, text, via=args.via)
    except DecisionError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    live = bool(card.notes and card.notes[-1].delivered_live)
    # Two different facts. Printing one for the other is the "silent no-op"
    # pattern: "sent" for something merely queued reads as delivered.
    print(f"{card.id} steered — " + (
        "the session has it now" if live
        else "queued; the session picks it up at its next prompt"
    ))
    return 0


def cmd_window(args: argparse.Namespace, store: DecisionStore) -> int:
    """Open the card window (what a raise does automatically)."""
    from adk.decisions.popup import show_queue

    return show_queue(store, start_id=args.id or "")


def cmd_cancel(args: argparse.Namespace, store: DecisionStore) -> int:
    try:
        # ``by`` is THIS session: the raiser may withdraw its own card without a
        # reason; anyone else must give --note (the store refuses otherwise).
        card = store.cancel(args.id, note=args.note or "",
                            by=_detect_session_id("") or None)
    except DecisionError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print(f"{card.id} withdrawn")
    return 0


def cmd_reconcile(args: argparse.Namespace, store: DecisionStore) -> int:
    """Cancel every open card under a dedupe-key prefix, and re-note the ones
    already cancelled in silence -- each with an audited reason."""
    by = _detect_session_id("") or os.getenv("USERNAME", "") or os.getenv("USER", "") or "cli"
    try:
        result = store.reconcile(args.dedupe_prefix, args.reason, by=by)
    except DecisionError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        print(f"reconciled {args.dedupe_prefix!r}: {len(result['cancelled'])} cancelled, "
              f"{len(result['renoted'])} re-noted")
        for cid in result["cancelled"]:
            print(f"  cancelled {cid}")
        for cid in result["renoted"]:
            print(f"  re-noted  {cid}")
    return 0


def cmd_promise(args: argparse.Namespace, store: DecisionStore) -> int:
    """Record work owed — an agent commitment with a deadline (promise plane).

    A promise BREACHES when overdue; it never expires. The host promise sweep
    (AitherOS-Promise-Sweep, every 15 min) breaches overdue promises and raises
    an owner escalation card, so a promise with no due time is refused here.
    """
    import time as _time

    due = (args.due or "").strip()
    deadline = None
    if due:
        try:
            deadline = _time.time() + parse_duration(due)
        except ValueError:
            try:
                deadline = _time.mktime(_time.strptime(due, "%Y-%m-%dT%H:%M"))
            except ValueError:
                try:
                    deadline = _time.mktime(_time.strptime(due, "%Y-%m-%d"))
                except ValueError:
                    deadline = None
    if deadline is None:
        print(f"cannot parse --due {args.due!r} (use 30m/2h/1d or ISO)", file=sys.stderr)
        return 2
    try:
        card = store.create(DecisionCard(
            id="",
            title=args.title,
            kind="promise",
            deadline=deadline,
            owed_by=args.owed_by or "",
            owed_to=args.owed_to or "",
            preconditions=list(args.precondition or []),
            summary=args.summary or "",
            source=DecisionSource(agent=args.agent or "cli",
                                  cwd=args.cwd or str(Path.cwd())),
        ))
    except DecisionError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    due = _time.strftime('%Y-%m-%d %H:%M', _time.localtime(deadline))
    print(f"{card.id} promise recorded (due {due})")
    return 0


def cmd_resolve(args: argparse.Namespace, store: DecisionStore) -> int:
    """Close an open promise as KEPT."""
    try:
        card = store.resolve(args.id, note=args.note or "")
    except DecisionError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print(f"{card.id} promise resolved")
    return 0


def cmd_watch(args: argparse.Namespace, store: DecisionStore) -> int:
    """Render cards as they appear. This is the poor-man's cockpit."""
    seen: set[str] = {c.id for c in store.list(status=None)} if args.only_new else set()
    interval = max(0.5, float(args.interval))
    print(f"watching {store.path} — ctrl-c to stop", file=sys.stderr)
    try:
        while True:
            for card in store.list(status=STATUS_OPEN):
                if card.id in seen:
                    continue
                seen.add(card.id)
                print_card(card)
            time.sleep(interval)
    except KeyboardInterrupt:
        return 0


def cmd_sweep(args: argparse.Namespace, store: DecisionStore) -> int:
    if getattr(args, "stale", False):
        return _sweep_stale(store, apply=bool(getattr(args, "apply", False)),
                            max_age_h=float(getattr(args, "max_age_h", 24.0) or 24.0),
                            as_json=bool(getattr(args, "json", False)))
    try:
        keep = parse_duration(args.keep)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    archive = Path(args.archive).expanduser() if args.archive else None
    try:
        removed = store.sweep(keep_closed_seconds=keep, archive=archive)
    except DecisionError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    where = f", archived under {archive}" if archive else ""
    busy = getattr(store, "last_sweep_busy", 0)
    tail = f"; {busy} busy, left for next time" if busy else ""
    print(f"swept {removed} closed card(s) older than {args.keep}{where}{tail}")
    return 0


def _sweep_stale(store: DecisionStore, *, apply: bool, max_age_h: float,
                 as_json: bool = False) -> int:
    """Retire open cards whose raising session is gone and which nobody waits on.

    Dry by default ON PURPOSE: this closes questions, so a bare ``--stale`` must
    only ever print what it would do. ``--apply`` is the audited pass the hourly
    host task runs. Credential, blocked and blocker cards are never eligible --
    ``retire_stale`` enforces that, this only reports it.
    """
    try:
        cards = store.retire_stale(max_age_h=max_age_h, dry_run=not apply)
    except DecisionError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    if as_json:
        print(json.dumps({
            "applied": apply,
            "max_age_h": max_age_h,
            "cards": [c.to_dict() for c in cards],
        }, indent=2))
        return 0
    verb = "retired" if apply else "would retire"
    print(f"{verb} {len(cards)} open card(s) whose session is gone "
          f"(older than {max_age_h:g}h)")
    for card in cards:
        reason = card.retire_reason or ""
        print(f"  {card.id}  {card.title[:60]}  — {reason}")
    if cards and not apply:
        print("  apply with:  adk decide sweep --stale --apply")
    return 0


# ── self-test ───────────────────────────────────────────────────────────────────


def _self_test() -> int:
    """Prove the store can still fail, and that the round-trip really round-trips.

    Every assertion here has a matching failure mode that would otherwise be
    silent: a card that stores but cannot be found, an answer that reports success
    without reaching the session, a corrupt file that empties the list.
    """
    failures: list[str] = []

    def check(name: str, condition: bool, detail: str = "") -> None:
        if condition:
            print(f"  ok   {name}")
        else:
            print(f"  FAIL {name} {detail}")
            failures.append(name)

    with tempfile.TemporaryDirectory() as tmp:
        os.environ["AITHER_DECISIONS_DIR"] = str(Path(tmp) / "cards")
        os.environ["AITHER_STEER_DIR"] = str(Path(tmp) / "steer")
        store = DecisionStore(Path(tmp) / "cards")

        # 1. a decision card with no options is refused
        try:
            store.create(DecisionCard(id="", title="bare", kind="decision"))
            check("refuses an optionless decision card", False, "it was accepted")
        except DecisionError:
            check("refuses an optionless decision card", True)

        # 2. a decision card with no default is refused
        try:
            store.create(DecisionCard(
                id="", title="no default", kind="decision",
                options=[DecisionOption(key="a", label="A")],
            ))
            check("refuses a card with no default", False, "it was accepted")
        except DecisionError:
            check("refuses a card with no default", True)

        # 3. a default that is not an option is refused
        try:
            store.create(DecisionCard(
                id="", title="bad default", kind="decision", default_key="zzz",
                options=[DecisionOption(key="a", label="A")],
            ))
            check("refuses a default that is not an option", False, "it was accepted")
        except DecisionError:
            check("refuses a default that is not an option", True)

        # 4. a real card stores and comes back
        card = store.create(DecisionCard(
            id="", title="Bridge the harness proxy", kind="decision", default_key="host",
            summary="The Veil proxy points at container-local loopback.",
            facts=["nothing listening on 127.0.0.1:8362", "AITHER_HARNESS_TOKEN unset"],
            options=[
                DecisionOption(key="host", label="host.docker.internal", recommended=True),
                DecisionOption(key="tunnel", label="AitherTunnel"),
            ],
            source=DecisionSource(session_id="selftest-session"),
        ))
        check("stores a valid card", bool(card.id))
        check("reads it back", store.get(card.id) is not None)
        check("lists it as open", any(c.id == card.id for c in store.list()))
        check("renders without raising", len(render_card(card)) > 0)
        check("renders markdown", "Bridge the harness proxy" in render_markdown(card))
        check("renders a row", card.id in render_row(card))

        # A Windows path inside an option must survive parsing. The colon form
        # cannot carry one, which is why the pipe form exists.
        windows = parse_option(r"repoint|Repoint to C:\Projects\Example|Drops the D: dep")
        check("an option can carry a Windows path",
              windows.key == "repoint"
              and windows.label == r"Repoint to C:\Projects\Example"
              and windows.consequence == "Drops the D: dep",
              f"got key={windows.key!r} label={windows.label!r} cons={windows.consequence!r}")
        legacy = parse_option("a:Plain label:and a consequence")
        check("the colon form still parses",
              legacy.key == "a" and legacy.label == "Plain label"
              and legacy.consequence == "and a consequence")

        # The box must be a box. A one-column drift in the header arithmetic is
        # invisible to every other assertion here and is exactly what shipped in
        # the first version, so it gets its own check at several widths.
        ragged: list[str] = []
        for width in (56, 72, 100):
            drawn = render_card(card, width=width).splitlines()
            widths = {len(line) for line in drawn}
            if len(widths) != 1:
                ragged.append(f"w={width} produced {sorted(widths)}")
        check("every rendered row is the same width", not ragged, "; ".join(ragged))

        # Long unbroken content must not blow the frame out either.
        wide = DecisionCard.from_dict({
            **card.to_dict(),
            "title": "x" * 300,
            "facts": ["y" * 200],
        })
        drawn = render_card(wide, width=72).splitlines()
        check("an over-long field still frames cleanly",
              len({len(line) for line in drawn}) == 1)

        # 5. path traversal in a card id is refused
        try:
            store.get("../../../etc/passwd")
            check("refuses a traversal id", False, "it was accepted")
        except DecisionError:
            check("refuses a traversal id", True)

        # 6. a corrupt file is skipped, not fatal
        (Path(tmp) / "cards" / "d-bad1.json").write_text("{not json", encoding="utf-8")
        listed = store.list()
        check("a corrupt card does not empty the list", any(c.id == card.id for c in listed))

        # 6b. free-text steering: reaches the session, does NOT close the card.
        # This is the half the first version lacked, and its absence is what
        # forced the owner back to the terminal to say anything but a button.
        steered = store.steer(card.id, "do the OTHER one first", via="selftest")
        check("records a free-text steer", bool(steered.notes)
              and steered.notes[-1].text == "do the OTHER one first")
        check("steering does NOT answer the card", steered.is_open,
              f"status became {steered.status}")
        steer_box = Path(tmp) / "steer" / "selftest-session"
        steer_files = list(steer_box.glob("*-steer.md")) if steer_box.exists() else []
        check("a steer reaches the session mailbox", len(steer_files) == 1,
              f"found {len(steer_files)}")
        if steer_files:
            check("the mailbox carries the owner's words",
                  "do the OTHER one first" in steer_files[0].read_text(encoding="utf-8"))
        try:
            store.steer(card.id, "   ")
            check("refuses an empty steer", False, "whitespace was accepted")
        except DecisionError:
            check("refuses an empty steer", True)
        # Two steers inside the same second must not overwrite each other.
        store.steer(card.id, "and check staging", via="selftest")
        steer_files = list(steer_box.glob("*-steer*.md"))
        check("a second steer does not clobber the first", len(steer_files) == 2,
              f"found {len(steer_files)}")

        # 7. answering delivers to the steering mailbox
        answered = store.answer(card.id, "tunnel", note="phone matters", via="selftest")
        check("records the answer", answered.answer == "tunnel")
        box = Path(tmp) / "steer" / "selftest-session"
        # `*-answer*` on purpose: a double delivery lands as `-answer-1.md`, and
        # a narrower glob would report the duplicate as a clean single write.
        delivered = list(box.glob("*-answer*.md")) if box.exists() else []
        check("delivers to the steering mailbox exactly once", len(delivered) == 1,
              f"found {len(delivered)} file(s)")
        if delivered:
            body = delivered[0].read_text(encoding="utf-8")
            check("mailbox names the answer", "tunnel" in body)
            check("mailbox carries the owner note", "phone matters" in body)

        # 8. answering twice loses
        try:
            store.answer(card.id, "host")
            check("refuses a second answer", False, "the race had two winners")
        except DecisionError:
            check("refuses a second answer", True)

        # 9. an expired card applies its default
        soon = store.create(DecisionCard(
            id="", title="expires immediately", kind="decision", default_key="a",
            options=[DecisionOption(key="a", label="A")],
            deadline=time.time() - 1,
        ))
        refreshed = store.list(status=None)
        expired = next((c for c in refreshed if c.id == soon.id), None)
        check("expires an overdue card", expired is not None and expired.status == "expired")
        check("applies the default on expiry", expired is not None and expired.answer == "a")

        # 10. sweep keeps open cards regardless of age
        keeper = store.create(DecisionCard(
            id="", title="ancient but open", kind="info",
        ))
        store._write(  # noqa: SLF001 - deliberately ageing a card for the test
            DecisionCard.from_dict({**keeper.to_dict(), "created_at": 0.0})
        )
        store.sweep(keep_closed_seconds=0)
        check("never sweeps an open card", store.get(keeper.id) is not None)
        check("sweeps a closed card", store.get(card.id) is None)

    print()
    if failures:
        print(f"SELF-TEST FAILED — {len(failures)} check(s): {', '.join(failures)}")
        return 1
    print("self-test passed — the store can still fail, and the round-trip round-trips")
    return 0


# ── argument parsing ────────────────────────────────────────────────────────────


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="adk decide",
        description="Raise and answer decision cards — structured asks instead of "
                    "a paragraph nobody reads.",
    )
    parser.add_argument("--self-test", action="store_true",
                        help="prove the store and the answer round-trip still work")
    sub = parser.add_subparsers(dest="command")

    ask = sub.add_parser("ask", help="raise a card")
    ask.add_argument("title", nargs="?", default="",
                     help="what is being asked (optional when --recipe supplies one)")
    ask.add_argument("--summary", default="", help="one or two lines: what you need to know")
    ask.add_argument("--detail", default="", help="longer context, shown under the summary")
    ask.add_argument("--option", action="append", metavar="key:Label:consequence",
                     help="repeatable; the consequence is what a phone reader needs")
    ask.add_argument("--recommend", default="", metavar="KEY", help="mark one option starred")
    ask.add_argument("--default", default="", metavar="KEY",
                     help="what happens if nobody answers (required for kind=decision)")
    ask.add_argument("--deadline", default="", metavar="30m",
                     help="apply the default after this long")
    ask.add_argument("--fact", action="append", help="repeatable; a measurement you took")
    ask.add_argument("--kind", default="decision", choices=("decision", "blocked", "info"))
    ask.add_argument("--credential", action="store_true",
                     help="ask for a secret: the owner types it into the masked field "
                          "in the awdesk Inbox and it goes to the vault, never the card")
    ask.add_argument("--secret-name", default="", metavar="VAULT_KEY",
                     help="vault key the value is written to (required with --credential)")
    ask.add_argument("--credential-format", default=None,
                     choices=("password", "api_key", "totp_seed", "custom"),
                     help="default api_key, or the recipe's format")
    ask.add_argument("--recipe", default="", metavar="ID",
                     help="fill the ask from config/credential_recipes.yaml: title, vault "
                          "key, format, why, dashboard, numbered steps and the permission "
                          "table; implies --credential and makes the card verifiable")
    ask.add_argument("--credential-scope", default="platform",
                     choices=("platform", "workspace", "user"))
    ask.add_argument("--credential-description", default="",
                     help="why we need it — shown to the owner (required with --credential)")
    ask.add_argument("--no-prompt", action="store_true",
                     help="with --credential: raise the card only; do not start awdesk "
                          "or bring a surface forward")
    ask.add_argument("--lane-override", default="", metavar="WHY",
                     help="with --credential: a no-secret lane matched (exit 3) and does "
                          "not fit -- say why; the owner reads it on the card")
    ask.add_argument("--urgency", default="normal",
                     choices=("low", "normal", "high", "critical"))
    ask.add_argument("--subject", default="", metavar="ID",
                     help="the object this card concerns, e.g. svc:Secrets, "
                          "secret:NAME, repo:owner/name, platform (off-grammar = none)")
    ask.add_argument("--check", default="", metavar="CHECK_ID",
                     help="an ACTION card: the name of a check in the host registry "
                          "(~/.aither/decisions/checks.json). When the owner answers "
                          "one of --check-on, the store runs it and steers this "
                          "session with the result. The card names a check, never a command.")
    ask.add_argument("--check-on", default="", metavar="KEYS",
                     help="comma-separated answer keys that trigger --check "
                          "(default: done,did_it,fixed,retry,check_now)")
    ask.add_argument("--session", default="", help="session id the answer routes back to")
    ask.add_argument("--transcript", default="", metavar="PATH",
                     help="the session transcript, so the card's context panel can show "
                          "what this session was DOING (an anchor, never a snapshot)")
    ask.add_argument("--session-pid", type=int, default=0, metavar="PID",
                     help="the LONG-LIVED process whose terminal this is about "
                          "(auto-resolved from the caller's ancestry when omitted; "
                          "a hook must pass it, because the hook itself exits at once)")
    ask.add_argument("--agent", default="", help="who is asking")
    ask.add_argument("--cwd", default="", help="working directory the ask is about")
    ask.add_argument("--branch", default="", help="git branch (auto-detected when omitted)")
    ask.add_argument("--wait", default="", metavar="30m",
                     help="block until answered, then print the answer")
    ask.add_argument("--card-recipe", default="", metavar="ID",
                     help="raise the card a registered card recipe describes (e.g. wake-failed); "
                          "exclusive with --option/--credential/--recipe")
    ask.add_argument("--var", action="append", metavar="NAME=VALUE",
                     help="repeatable; a variable for --card-recipe")
    ask.add_argument("--popup", action="store_true",
                     help="explicitly open the legacy Tk decision popup window "
                          "(default routes to awdesk / Decisions inbox / desktop notification)")
    ask.add_argument("--json", action="store_true")
    ask.add_argument("--quiet", action="store_true", help="suppress the notify report")

    listing = sub.add_parser("list", help="what is waiting")
    listing.add_argument("--all", action="store_true", help="include closed cards")
    listing.add_argument("--session", default="")
    listing.add_argument("--order", default="age", choices=("age", "queue"),
                         help="age: oldest first; queue: the shared rank "
                              "(credential/blocked, urgency, age)")
    listing.add_argument("--group", action="store_true",
                         help="group as Needs you / Older than 7 days, exactly as "
                              "the window, awdesk, Fairy and Alt+Space do")
    listing.add_argument("--json", action="store_true")

    show = sub.add_parser("show", help="one card in full")
    show.add_argument("id")
    show.add_argument("--json", action="store_true")
    show.add_argument("--markdown", action="store_true")

    wait = sub.add_parser(
        "wait",
        help="block until an existing card is answered or closed, then print the answer",
    )
    wait.add_argument("id", help="decision card id (e.g. d-7f3a)")
    wait.add_argument("--timeout", default="30m", metavar="10m",
                      help="how long to wait before exiting 1 (default: 30m)")
    wait.add_argument("--json", action="store_true")

    answer = sub.add_parser("answer", help="answer a card and steer the session")
    answer.add_argument("id")
    # Optional: a credential card must NOT take a positional choice — its value
    # is entered via the masked prompt (secure_prompt.py).
    answer.add_argument("choice", nargs="?", default="")
    answer.add_argument("--note", default="", help="anything the agent should also know")
    answer.add_argument("--via", default="cli")

    steer = sub.add_parser(
        "steer", help="send free text to the raising session WITHOUT answering the card")
    steer.add_argument("id")
    steer.add_argument("text", nargs="+", help="what the session should do")
    steer.add_argument("--via", default="cli")

    window = sub.add_parser("window", help="open the card window on what is waiting")
    window.add_argument("id", nargs="?", default="", help="start on this card")

    verify = sub.add_parser(
        "credential-verify",
        help="run a credential card's recipe probe inside the fleet; record id/status/"
             "scopes on the card as facts, never the value (exit 1 if a scope is missing)")
    verify.add_argument("id")
    verify.add_argument("--json", action="store_true")

    cancel = sub.add_parser("cancel", help="withdraw a card you no longer need answered")
    cancel.add_argument("id")
    cancel.add_argument("--note", default="",
                        help="why it is withdrawn (required unless you raised it)")

    reconcile = sub.add_parser(
        "reconcile",
        help="cancel open cards under a dedupe-key prefix, and re-note silent cancels")
    reconcile.add_argument("--dedupe-prefix", required=True, metavar="P")
    reconcile.add_argument("--reason", required=True, metavar="R",
                           help="recorded on every card touched")
    reconcile.add_argument("--json", action="store_true")

    promise = sub.add_parser(
        "promise", help="record work owed (an agent commitment with a due time)")
    promise.add_argument("title")
    promise.add_argument("--due", required=True, metavar="30m|ISO",
                         help="when the promise must be kept; overdue promises BREACH")
    promise.add_argument("--owed-by", default="", help="agent identity making the promise")
    promise.add_argument("--owed-to", default="", help="who it is owed to")
    promise.add_argument("--precondition", action="append",
                         help="repeatable; a fact that must hold for the promise to be kept")
    promise.add_argument("--summary", default="")
    promise.add_argument("--agent", default="")
    promise.add_argument("--cwd", default="")

    resolve = sub.add_parser("resolve", help="close an open promise")
    resolve.add_argument("id")
    resolve.add_argument("--note", default="")

    watch = sub.add_parser("watch", help="render cards as they appear")
    watch.add_argument("--interval", default="2.0")
    watch.add_argument("--only-new", action="store_true",
                       help="ignore cards that already existed at startup")

    sweep = sub.add_parser("sweep", help="delete old CLOSED cards (open cards are kept)")
    sweep.add_argument("--keep", default="7d")
    sweep.add_argument(
        "--archive", default=None, metavar="DIR",
        help="zip each swept card into DIR/cards-YYYY-MM.zip before removing it (reversible)")
    sweep.add_argument(
        "--stale", action="store_true",
        help="instead of deleting closed cards, RETIRE open cards whose raising "
             "session is gone and which nobody is waiting on; dry run unless --apply")
    sweep.add_argument("--apply", action="store_true",
                       help="with --stale: really retire them (default is a dry run)")
    sweep.add_argument("--max-age-h", type=float, default=24.0, metavar="H",
                       help="with --stale: minimum age in hours (default 24)")
    sweep.add_argument("--json", action="store_true")

    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    # Windows consoles here are cp1252, and this command prints card text the
    # agent wrote — an em dash or an arrow in it would raise UnicodeEncodeError
    # and turn a successful answer into a traceback AFTER the answer was already
    # recorded, which reads as a failure that did not happen.
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")  # type: ignore[union-attr]
        except (AttributeError, ValueError):
            # A stream that cannot be reconfigured (a pipe wrapper, a captured
            # buffer) is fine — it just does not get the guarantee.
            continue

    parser = build_parser()
    args = parser.parse_args(argv)

    if args.self_test:
        return _self_test()
    if not args.command:
        parser.print_help()
        return 0

    try:
        store = DecisionStore()
    except OSError as exc:
        # Cannot reach the store at all. Exit 2, never 0 — "I could not look" is
        # not "nothing is waiting".
        print(f"cannot open the decision store: {exc}", file=sys.stderr)
        return 2

    handler = {
        "ask": cmd_ask,
        "list": cmd_list,
        "show": cmd_show,
        "wait": cmd_wait,
        "answer": cmd_answer,
        "steer": cmd_steer,
        "credential-verify": cmd_credential_verify,
        "window": cmd_window,
        "cancel": cmd_cancel,
        "reconcile": cmd_reconcile,
        "promise": cmd_promise,
        "resolve": cmd_resolve,
        "watch": cmd_watch,
        "sweep": cmd_sweep,
    }[args.command]
    return handler(args, store)


if __name__ == "__main__":
    raise SystemExit(main())
