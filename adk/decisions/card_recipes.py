"""Card recipes: an OPTIONS card raised from a template, whose answer becomes an action.

A credential recipe (``recipes.py``) is a different animal: it forces
``kind="credential"``, which the store then refuses to give options or a
default to, because a credential's value travels to the vault and never through
the card. So a template for an ordinary *decidable* card cannot live there, and
it does not: this registry is code, one dict per recipe, no YAML.

Two properties are the whole point, and each exists because of a failure mode
that has a name:

1. **One failing streak raises exactly ONE card.** The producer calls the CLI on
   every failing pass, so without a dedupe key a job failing every minute would
   raise a card every minute — and, worse, would raise a FRESH one the moment
   the owner answered the last. The recipe stamps a streak-scoped
   ``dedupe_key`` and the store refuses a second card for it whatever its
   status, so answering ends the ask instead of restarting it.

2. **The answer is applied, not merely recorded.** These cards have no session:
   a scheduler raised them, and the text-steering path returns early for a card
   with no session id. So the action hook lives in the store's state
   TRANSITION — every answer path (terminal reply, chat DM, the window, a
   deadline expiring) already goes through it — and the mapping from an option
   key to an argv LIST lives here beside the options it answers.

The argv is a list and never a shell string, ``argv[0]`` is resolved from the
environment to an absolute file that must exist, and the only variable
interpolated into it is re-validated against a strict name pattern AT APPLY
TIME — because the input at that point is a JSON file on disk, not the
command-line argument that was checked when the card was raised.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import time
from typing import Any, Optional

from adk.decisions.store import DecisionCard, DecisionOption, DecisionSource

#: Job names reach an argv element, so they are checked before anything is built.
#: The first character must be alphanumeric, which is what stops a name ever
#: becoming an OPTION to the command it is passed to (``-name``, ``--help``).
_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")

#: How long a synchronous action may take before it is abandoned. A detached
#: action is never waited on at all — see ``apply_answer``.
SYNC_TIMEOUT_SECONDS = 30.0

#: Where ``argv[0]`` comes from. The environment of the process APPLYING the
#: answer, never the card: a payload that could name its own binary would make
#: every card a code-execution primitive.
BIN_ENV = "AWRISE_BIN"
BIN_NAME = "awrise"

#: Windows allocates a console for a console program that has none, and a card is
#: answered from a DETACHED process — which has none. Without this flag a window
#: flashes on the owner's desktop, takes focus, and eats whatever they were
#: typing. Zero on POSIX, where the argument is accepted and means nothing.
_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

#: A ``steerback`` value that is this PREFIX (rather than an argv template
#: tuple) is applied through a named Python builder instead of
#: ``str.format`` substitution. ``wake-failed``'s only interpolated var is a
#: job NAME, already constrained to ``_NAME_RE`` — safe inside a template
#: string. ``wakes-add``/``wakes-set-command`` interpolate a shell COMMAND,
#: which routinely contains ``{``/``}`` (brace expansion, JSON, f-strings);
#: running THAT through ``str.format`` as a positional would raise on stray
#: braces or, worse, silently consume an unrelated recipe var. A builder reads
#: the raw value straight off the card and hands it to the same
#: ``build_add_argv``/``build_set_argv`` the daemon's own routes use — one
#: validator for "is this safe in an argv element", not two.
BUILDER_PREFIX = "builder:"


class CardRecipeError(Exception):
    """A recipe or variable problem the caller should print and exit 2 on."""


CARD_RECIPES: dict[str, dict[str, Any]] = {
    "wake-failed": {
        "producer": "awrise",
        #: THE ENTITLEMENT THIS RECIPE'S ANSWER SPENDS.
        #:
        #: Answering this card spawns `awrise disable|run --name <job>` on the
        #: owner's host — exactly what POST /wakes/{name}/{disable,run} does, and
        #: those routes are gated on `wakes:mutate`. Measured 2026-09-18: the card
        #: door was gated on the daemon bearer ALONE, so a token refused at
        #: /wakes/x/run reached the identical spawn by raising a `wake-failed`
        #: card and answering it. A recipe that can spawn therefore NAMES the
        #: entitlement its answer spends, and `_invariants` refuses to build a
        #: card for a spawning recipe that names none (fail-closed: a new recipe
        #: is ungatable only by deliberately declaring "" and failing the check).
        "entitlement": "wakes:mutate",
        "required": ("job", "first_failure_ts", "n"),
        "optional": ("last_state", "last_reason", "last_wake_id", "every", "run",
                     "output_tail", "home"),
        #: Variables that reach an argv element. Validated at RAISE time and
        #: again at APPLY time, against ``_NAME_RE``.
        "name_vars": ("job",),
        "defaults": {
            "last_state": "failure",
            "last_reason": "unknown",
            "last_wake_id": "unknown",
            "every": "its schedule",
            "run": "(not recorded)",
            "output_tail": "(no output captured)",
            "home": "~/.aither/awrise",
        },
        #: A card is read on a phone. An unbounded command line or output tail
        #: pushes the options off the screen, which is the one thing that must
        #: never happen to a decidable card.
        "truncate": {"run": 120, "output_tail": 600},
        "kind": "decision",
        #: high, not normal: the chat lane filters below high, so a normal card
        #: would be raised, stored, and reach nobody.
        "urgency": "high",
        "deadline_seconds": 24 * 3600,
        #: Streak-scoped: a new first failure (i.e. a success reset the streak)
        #: is a new question and gets a new card.
        "dedupe_key": "awrise:wake-failed:{job}:{first_failure_ts}",
        #: Every card for this job, whatever its timestamp. The guard for the
        #: case the key cannot cover: the producer recomputing the first-failure
        #: timestamp mid-streak.
        "dedupe_prefix": "awrise:wake-failed:{job}:",
        #: The universe object the card concerns (NOT the dedupe subject above):
        #: the job itself, so a surface can draw the card on it.
        "subject": "routine:{job}",
        "title": "Wake '{job}' has failed {n}x in a row",
        "summary": ("awrise job {job} ({every}) has failed {n} consecutive wakes since "
                    "{first_failure_ts}. Last: {last_state} - {last_reason}."),
        "detail": "run: {run}\n\noutput tail:\n{output_tail}\n\nledger: {home}/ledger/",
        "facts": ("job: {job}", "first failure: {first_failure_ts}",
                  "last wake: {last_wake_id}", "streak: {n}"),
        "options": (
            {"key": "fix", "label": "Investigate & fix with Aither",
             "consequence": "awrise investigate --name {job} --dispatch is started detached: "
                            "an agent session on the harness daemon gets this wake's why, "
                            "cause and output tail and fixes the cause; the schedule is "
                            "unchanged",
             "recommended": True},
            {"key": "run_now", "label": "Retry once now",
             "consequence": "awrise run --name {job} is started detached (pid recorded on "
                            "the card); read the outcome in the wake list; the schedule and "
                            "streak are unchanged unless it succeeds"},
            {"key": "keep", "label": "Acknowledge (keep scheduled)",
             "consequence": "no change; this streak is not re-raised - a new streak "
                            "(new first failure) raises a new card"},
            {"key": "disable", "label": "Disable this wake (retire)",
             "consequence": "only if retiring this job: awrise disable --name {job} stops "
                            "waking it until you re-enable"},
        ),
        #: The default is what a free-text reply and a deadline both apply, so it
        #: is the ONLY branch that may be reached by accident — and its argv is
        #: None, so neither path can ever spawn a process.
        "default_key": "keep",
        "steerback": {
            "disable": (BIN_NAME, "disable", "--name", "{job}"),
            "keep": None,
            "run_now": (BIN_NAME, "run", "--name", "{job}"),
            #: The brief is built by awrise from its OWN ledger -- never from card
            #: text, which is attacker-writable -- so the only interpolated var is
            #: the job name, re-validated at apply time like the other two.
            "fix": (BIN_NAME, "investigate", "--name", "{job}", "--dispatch"),
        },
        #: Started and NOT waited on. The process applying the answer is the
        #: owner's reply channel; blocking it for the length of a scheduled job
        #: stalls the channel, and a timeout kill would abort the very run the
        #: owner just asked for.
        "detach": ("run_now", "fix"),
    },
    "wake-proposal": {
        "producer": "awrise",
        #: Answering this card spawns `awrise investigate --dispatch --apply-proposal`
        #: or `awrise disable` on the owner's host, spending `wakes:mutate`.
        "entitlement": "wakes:mutate",
        "required": ("job", "root_cause", "proposal"),
        "optional": ("tried", "first_failure_ts", "n", "pr_url", "every", "home"),
        #: Only the job name reaches an argv element — validated at RAISE time
        #: and re-validated at APPLY time against `_NAME_RE`.
        "name_vars": ("job",),
        "defaults": {
            "tried": "(checked failure ledger and local service health)",
            "first_failure_ts": "current",
            "n": "3",
            "pr_url": "(none)",
            "every": "its schedule",
            "home": "~/.aither/awrise",
        },
        "truncate": {"root_cause": 220, "proposal": 400, "tried": 600, "pr_url": 200},
        "kind": "decision",
        "urgency": "high",
        "deadline_seconds": 48 * 3600,
        #: One proposal per failing streak, and at most one open proposal per job.
        "dedupe_key": "awrise:wake-proposal:{job}:{first_failure_ts}",
        "dedupe_prefix": "awrise:wake-proposal:{job}:",
        "subject": "routine:{job}",
        "title": "Proposal to fix wake '{job}'",
        "summary": "Root cause: {root_cause} — Proposal: {proposal}",
        "detail": (
            "Root cause:\n{root_cause}\n\n"
            "Proposed solution:\n{proposal}\n\n"
            "What Aither already checked / tried:\n{tried}\n\n"
            "PR / artifact: {pr_url}\n"
            "Schedule: {every} · streak: {n}x since {first_failure_ts}\n"
            "Ledger: {home}/ledger/"
        ),
        "facts": (
            "job: {job}",
            "cause: {root_cause}",
            "streak: {n}x since {first_failure_ts}",
        ),
        "options": (
            {"key": "approve", "label": "Approve & apply proposal",
             "consequence": "awrise investigate --name {job} --dispatch --apply-proposal runs "
                            "detached to apply the approved fix and verify with awrise run",
             "recommended": True},
            {"key": "disable", "label": "Retire (disable) this wake",
             "consequence": "awrise disable --name {job} stops scheduling this job until "
                            "re-enabled"},
            {"key": "snooze", "label": "Defer (keep scheduled as-is)",
             "consequence": "no change now; this streak will not re-raise another proposal"},
        ),
        #: Default never spawns — an ignored or expired proposal stays safe.
        "default_key": "snooze",
        "steerback": {
            "approve": (BIN_NAME, "investigate", "--name", "{job}", "--dispatch", "--apply-proposal"),
            "disable": (BIN_NAME, "disable", "--name", "{job}"),
            "snooze": None,
        },
        "detach": ("approve",),
    },
    "wakes-add": {
        "producer": "wakes-api",
        #: POST /wakes registers a job that RUNS ARBITRARY HOST COMMANDS on a
        #: schedule the caller also names — the single highest-value spawn this
        #: daemon exposes, and the daemon route only ever RAISES this card
        #: (202 pending); nothing is spawned until the owner answers "create".
        #: A stricter tier than `wakes:mutate` (which only turns an
        #: already-owner-vetted job on/off) on purpose: holding it lets a
        #: caller PUT a new command in front of the owner, holding
        #: `wakes:mutate` alone does not.
        "entitlement": "wakes:create",
        "required": ("name", "command", "every"),
        "optional": ("cwd", "timeout", "requested_by"),
        #: Only "name" reaches an argv element through `str.format` (the
        #: builder below reads command/every/cwd/timeout straight off the
        #: card, re-validated with `adk.wakes.valid_payload` — see
        #: `BUILDER_PREFIX`).
        "name_vars": ("name",),
        "defaults": {"cwd": "", "timeout": "", "requested_by": "api"},
        "kind": "decision",
        #: high: the chat lane filters below high, and a card offering to
        #: register a new scheduled command is exactly what must reach the
        #: owner rather than sit unread.
        "urgency": "high",
        "deadline_seconds": 24 * 3600,
        #: One open card per proposed NAME — a retried POST /wakes for the
        #: same name answers the existing card instead of stacking a second.
        "dedupe_key": "awrise:wakes-add:{name}",
        "dedupe_prefix": "awrise:wakes-add:{name}:",
        "title": "Create new wake '{name}'?",
        "summary": ("{requested_by} asked to register a NEW scheduled job '{name}', "
                    "running every {every}. It will start on that schedule the moment "
                    "you approve it."),
        "detail": "command: {command}\nevery: {every}\ncwd: {cwd}\ntimeout: {timeout}",
        "facts": ("name: {name}", "every: {every}", "requested via: {requested_by}"),
        "options": (
            {"key": "create", "label": "Create it",
             "consequence": "awrise add --name {name} --every {every} --run <command> "
                            "registers the job; it starts running on its own schedule "
                            "immediately"},
            {"key": "deny", "label": "Don't create it",
             "consequence": "no change; the job is never registered",
             "recommended": True},
        ),
        #: Default never spawns — a free-text reply or an expired deadline
        #: must never create an unattended scheduled command.
        "default_key": "deny",
        "steerback": {
            "create": BUILDER_PREFIX + "wakes_add",
            "deny": None,
        },
    },
    "wakes-set-command": {
        "producer": "wakes-api",
        #: PATCH /wakes/{name} changing `command` is the SAME capability as
        #: `wakes-add` — it replaces what an already-scheduled job runs — so it
        #: spends the same `wakes:create` tier, not the `wakes:mutate` that
        #: gates enable/disable/run and a non-command PATCH (every/timeout/cwd
        #: alone never changes WHAT runs, only when/where).
        "entitlement": "wakes:create",
        "required": ("name", "command"),
        "optional": ("every", "cwd", "timeout", "requested_by"),
        "name_vars": ("name",),
        "defaults": {"every": "", "cwd": "", "timeout": "", "requested_by": "api"},
        "kind": "decision",
        "urgency": "high",
        "deadline_seconds": 24 * 3600,
        #: One open card per job — a second command change proposed while the
        #: first is still pending answers that one rather than stacking.
        "dedupe_key": "awrise:wakes-set-command:{name}",
        "dedupe_prefix": "awrise:wakes-set-command:{name}:",
        "title": "Change what wake '{name}' runs?",
        "summary": ("{requested_by} asked to change what '{name}' RUNS. This takes effect "
                    "on the job's NEXT scheduled wake if you approve it."),
        "detail": "new command: {command}\nevery: {every}\ncwd: {cwd}\ntimeout: {timeout}",
        "facts": ("name: {name}", "requested via: {requested_by}"),
        "options": (
            {"key": "apply", "label": "Apply the change",
             "consequence": "awrise set --name {name} run=<command> changes what this job "
                            "runs; other supplied fields (every/timeout/cwd) change with it"},
            {"key": "deny", "label": "Don't change it",
             "consequence": "no change; the job keeps running its current command",
             "recommended": True},
        ),
        "default_key": "deny",
        "steerback": {
            "apply": BUILDER_PREFIX + "wakes_set",
            "deny": None,
        },
    },
    "ring-promote": {
        "producer": "fleet-ops",
        #: Answering "approve" triggers POST /ops/fleet/promote-apply on the
        #: harness daemon, which can fast-forward aitheros-ui release, retag
        #: prod OCI images, and publish tenant portals — gated on `fleet:promote`.
        "entitlement": "fleet:promote",
        "required": ("source_ring", "target_ring", "promotion_id"),
        "optional": ("ui_sha", "oci_digest", "tenants", "requested_by"),
        "name_vars": ("source_ring", "target_ring", "promotion_id"),
        "defaults": {
            "ui_sha": "(head)",
            "oci_digest": "(latest)",
            "tenants": "all",
            "requested_by": "api",
        },
        "truncate": {
            "ui_sha": 40,
            "oci_digest": 80,
            "tenants": 120,
            "requested_by": 80,
        },
        "kind": "decision",
        "urgency": "high",
        "deadline_seconds": 24 * 3600,
        "dedupe_key": "fleet:ring-promote:{source_ring}:{target_ring}:{promotion_id}",
        "dedupe_prefix": "fleet:ring-promote:{source_ring}:{target_ring}:",
        "subject": "fleet:{target_ring}",
        "title": "Promote ring '{source_ring}' -> '{target_ring}'?",
        "summary": (
            "{requested_by} requested ring promotion {source_ring} -> {target_ring} "
            "(id: {promotion_id}, tenants: {tenants})."
        ),
        "detail": (
            "promotion_id: {promotion_id}\n"
            "source_ring: {source_ring}\n"
            "target_ring: {target_ring}\n"
            "ui_sha: {ui_sha}\n"
            "oci_digest: {oci_digest}\n"
            "tenants: {tenants}"
        ),
        "facts": (
            "source: {source_ring}",
            "target: {target_ring}",
            "promotion_id: {promotion_id}",
            "ui_sha: {ui_sha}",
        ),
        "options": (
            {
                "key": "approve",
                "label": "Approve & promote {source_ring} -> {target_ring}",
                "consequence": (
                    "POST /ops/fleet/promote-apply runs asynchronously to fast-forward "
                    "aitheros-ui, tag ghcr.io/aitherium/awnix:{target_ring}, and publish "
                    "tenant portals"
                ),
                "recommended": False,
            },
            {
                "key": "deny",
                "label": "Reject / keep {target_ring} unchanged",
                "consequence": "no change; {target_ring} remains unchanged",
                "recommended": True,
            },
        ),
        #: Expired or free-text replies MUST default to deny — never promote.
        "default_key": "deny",
        "detach": ("approve",),
        "steerback": {
            "approve": BUILDER_PREFIX + "ring_promote",
            "deny": None,
        },
    },
}


# ── registry ───────────────────────────────────────────────────────────────────


def recipe_ids() -> list[str]:
    return sorted(CARD_RECIPES)


def get_recipe(recipe_id: str) -> dict[str, Any]:
    want = (recipe_id or "").strip()
    if want not in CARD_RECIPES:
        raise CardRecipeError(
            f"unknown card recipe {want!r}; known: " + ", ".join(recipe_ids()))
    return CARD_RECIPES[want]


#: What a card whose recipe THIS BUILD DOES NOT KNOW demands. Nobody's token
#: carries it, so a scoped principal is refused and the owner ("*") is not — the
#: fail-closed reading of "a newer producer raised a card I cannot classify".
UNKNOWN_RECIPE_ENTITLEMENT = "decisions:recipe:unknown"


def recipe_entitlement(recipe_id: str) -> str:
    """The entitlement a caller must hold to raise or answer this recipe's cards.

    "" only for a recipe that can spawn NOTHING (every steerback argv is None);
    such a card is a note, and answering it is not a capability. An unknown
    recipe id answers ``UNKNOWN_RECIPE_ENTITLEMENT`` rather than "" — an
    unrecognised recipe must never read as "needs no permission".
    """
    recipe = CARD_RECIPES.get((recipe_id or "").strip())
    if recipe is None:
        return UNKNOWN_RECIPE_ENTITLEMENT
    declared = str(recipe.get("entitlement") or "").strip()
    if declared:
        return declared
    if _can_spawn(recipe):
        # Declared nothing but CAN spawn: _invariants already refuses to build
        # such a card, and this is the second half of the same fail-closed
        # decision for a card already on disk from an older build.
        return UNKNOWN_RECIPE_ENTITLEMENT
    return ""


def _can_spawn(recipe: dict[str, Any]) -> bool:
    """Does ANY answer to this recipe start a process?"""
    steerback = recipe.get("steerback")
    if not isinstance(steerback, dict):
        return False
    return any(template is not None for template in steerback.values())


def spawns_on(recipe_id: str, choice: str) -> bool:
    """Would answering ``choice`` on this recipe start a process?"""
    recipe = CARD_RECIPES.get((recipe_id or "").strip())
    if recipe is None:
        return False
    steerback = recipe.get("steerback")
    if not isinstance(steerback, dict):
        return False
    return steerback.get((choice or "").strip()) is not None


def _invariants(recipe_id: str, recipe: dict[str, Any]) -> list[str]:
    """Structural problems in a recipe. Empty means the recipe is answerable.

    These are the properties every surface relies on and none of them can check:
    an option with no argv entry silently does nothing when answered, and a
    default whose argv is not None turns "the owner ignored it" into a spawn.
    """
    problems: list[str] = []
    options = recipe.get("options") or ()
    keys = [str(o.get("key", "")) for o in options]
    steerback = recipe.get("steerback")
    if not isinstance(steerback, dict):
        return [f"{recipe_id}: no steerback map"]
    if sorted(keys) != sorted(steerback):
        problems.append(
            f"{recipe_id}: option keys {sorted(keys)} != steerback keys {sorted(steerback)}")
    default = recipe.get("default_key", "")
    if default not in keys:
        problems.append(f"{recipe_id}: default_key {default!r} is not an option")
    elif steerback.get(default) is not None:
        problems.append(
            f"{recipe_id}: steerback[{default!r}] must be None - the default is applied by a "
            "deadline and by a free-text reply, so it must never spawn anything")
    if len(options) < 2:
        problems.append(f"{recipe_id}: fewer than two options is not a decision")
    for key in recipe.get("detach", ()):
        if key not in steerback:
            problems.append(f"{recipe_id}: detach names {key!r}, which is not an option")
    # A recipe whose answer spawns is a CAPABILITY, and a capability with no name
    # cannot be gated: the daemon would have nothing to check the caller against,
    # and the card door would be a way around whatever route offers the same verb.
    if _can_spawn(recipe) and not str(recipe.get("entitlement") or "").strip():
        problems.append(
            f"{recipe_id}: answering it spawns a process, so it must declare "
            "'entitlement' - the permission the answering caller must hold")
    return problems


def check_all() -> list[str]:
    problems: list[str] = []
    for recipe_id, recipe in sorted(CARD_RECIPES.items()):
        problems.extend(_invariants(recipe_id, recipe))
    return problems


# ── raising ────────────────────────────────────────────────────────────────────


def _fill(recipe: dict[str, Any], variables: dict[str, str]) -> dict[str, str]:
    """Validated, defaulted, truncated variables — or raise CardRecipeError."""
    required = tuple(recipe.get("required") or ())
    optional = tuple(recipe.get("optional") or ())
    known = set(required) | set(optional)

    supplied = {str(k): ("" if v is None else str(v)) for k, v in (variables or {}).items()}
    unknown = sorted(set(supplied) - known)
    if unknown:
        raise CardRecipeError(
            "unknown var(s): " + ", ".join(unknown) + "; known: " + ", ".join(sorted(known)))

    missing = [name for name in required if not supplied.get(name, "").strip()]
    if missing:
        raise CardRecipeError("needs: " + ", ".join(missing))

    filled: dict[str, str] = {}
    defaults = recipe.get("defaults") or {}
    for name in known:
        value = supplied.get(name, "").strip()
        if not value:
            value = str(defaults.get(name, ""))
        filled[name] = value

    for name in recipe.get("name_vars") or ():
        if not _NAME_RE.match(filled.get(name, "")):
            raise CardRecipeError(
                f"invalid {name} name {filled.get(name, '')!r}: it must start with a letter or "
                "digit and carry only letters, digits, dot, dash or underscore")

    for name, limit in (recipe.get("truncate") or {}).items():
        value = filled.get(name, "")
        if len(value) > limit:
            filled[name] = value[: limit - 1] + "…"
    return filled


def build_card(
    recipe_id: str,
    variables: dict[str, str],
    *,
    now: Optional[float] = None,
    source: Optional[DecisionSource] = None,
) -> DecisionCard:
    """The card a recipe describes, filled from ``variables``. Never writes."""
    recipe = get_recipe(recipe_id)
    try:
        filled = _fill(recipe, variables)
    except CardRecipeError as exc:
        raise CardRecipeError(f"recipe {recipe_id} {exc}") from exc

    problems = _invariants(recipe_id, recipe)
    if problems:
        # A malformed recipe must not become a card whose answer does nothing.
        raise CardRecipeError("; ".join(problems))

    options = [
        DecisionOption(
            key=str(spec["key"]),
            label=str(spec.get("label") or spec["key"]),
            consequence=str(spec.get("consequence") or "").format(**filled),
            recommended=bool(spec.get("recommended")),
        )
        for spec in recipe["options"]
    ]
    stamp = time.time() if now is None else float(now)
    deadline_seconds = recipe.get("deadline_seconds")
    card_source = source or DecisionSource(
        agent=str(recipe.get("producer") or ""),
        session_id="",
        steer_channel="",
    )
    return DecisionCard(
        id="",
        title=str(recipe["title"]).format(**filled),
        summary=str(recipe.get("summary") or "").format(**filled),
        detail=str(recipe.get("detail") or "").format(**filled),
        kind=str(recipe.get("kind") or "decision"),
        urgency=str(recipe.get("urgency") or "normal"),
        options=options,
        default_key=str(recipe.get("default_key") or ""),
        facts=[str(f).format(**filled) for f in (recipe.get("facts") or ())],
        source=card_source,
        created_at=stamp,
        deadline=(stamp + float(deadline_seconds)) if deadline_seconds else None,
        dedupe_key=str(recipe.get("dedupe_key") or "").format(**filled),
        card_recipe=recipe_id,
        recipe_vars=dict(filled),
        # Optional; the store normalises an off-grammar fill to "".
        subject=str(recipe.get("subject") or "").format(**filled),
    )


def dedupe_prefix(recipe_id: str, variables: dict[str, str]) -> str:
    """The "no second OPEN card for this subject" prefix, or "" when the recipe has none."""
    recipe = get_recipe(recipe_id)
    template = str(recipe.get("dedupe_prefix") or "")
    if not template:
        return ""
    filled = _fill(recipe, variables)
    return template.format(**filled)


# ── applying the answer ────────────────────────────────────────────────────────


def resolve_bin() -> str:
    """Absolute path of the producer CLI, or "" when it is not installed here."""
    raw = os.environ.get(BIN_ENV, "").strip() or (shutil.which(BIN_NAME) or "")
    if not raw:
        return ""
    resolved = os.path.abspath(raw)
    return resolved if os.path.isfile(resolved) else ""


def _detached(argv: list[str]) -> "subprocess.Popen[bytes]":
    kwargs: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
    }
    if os.name == "nt":
        # NOT DETACHED_PROCESS: Windows ignores CREATE_NO_WINDOW when the two are
        # combined, so the child has NO console, and the first console program it
        # starts (a .cmd launcher running python) allocates a visible one — a
        # terminal tab that takes focus. A hidden console is inherited instead.
        kwargs["creationflags"] = (
            getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
            | _CREATE_NO_WINDOW
        )
    else:
        kwargs["start_new_session"] = True
    return subprocess.Popen(argv, **kwargs)


_NON_AWRISE_BUILDERS = frozenset({"ring_promote"})
_VALID_RING_TRANSITIONS = frozenset({("dev", "staging"), ("staging", "prod")})


def _read_harness_token() -> str:
    env_tok = os.environ.get("AITHER_HARNESS_TOKEN", "").strip()
    if env_tok:
        return env_tok
    from pathlib import Path

    token_path = Path.home() / ".aither" / "harness_token"
    try:
        return token_path.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _apply_ring_promote(safe: dict[str, str], card: DecisionCard) -> tuple[bool, str]:
    """Dispatch an approved ``ring-promote`` Decision Card to ``/ops/fleet/promote-apply``.

    Reads the harness bearer token at apply time (never stored in card JSON) and
    re-validates ``source_ring``, ``target_ring``, and ``promotion_id`` at apply time.
    """
    import json
    import urllib.error
    import urllib.request

    source_ring = (safe.get("source_ring") or "").strip()
    target_ring = (safe.get("target_ring") or "").strip()
    promotion_id = (safe.get("promotion_id") or "").strip()

    if (source_ring, target_ring) not in _VALID_RING_TRANSITIONS:
        return False, (
            f"refused: invalid ring transition {source_ring!r} -> {target_ring!r} at apply time"
        )
    if not promotion_id or not _NAME_RE.match(promotion_id):
        return False, "refused: promotion_id invalid at apply time"

    token = _read_harness_token()
    if not token:
        return False, "refused: harness token missing at apply time"

    base_url = (os.environ.get("AITHER_HARNESS_URL") or "http://127.0.0.1:8362").strip().rstrip("/")
    url = f"{base_url}/ops/fleet/promote-apply"
    payload = json.dumps({
        "source": source_ring,
        "target": target_ring,
        "promotion_id": promotion_id,
        "card_id": getattr(card, "id", "") or "",
        "async": True,
    }).encode("utf-8")

    req = urllib.request.Request(url, data=payload, method="POST")
    req.add_header("Content-Type", "application/json")
    req.add_header("Authorization", f"Bearer {token}")
    req.add_header("User-Agent", "aither-decisions-recipes/1.0")
    try:
        with urllib.request.urlopen(req, timeout=10.0) as resp:
            status = int(getattr(resp, "status", 200) or 200)
            return (
                200 <= status < 300,
                f"POST /ops/fleet/promote-apply {source_ring}->{target_ring} "
                f"({promotion_id}) -> HTTP {status}",
            )
    except urllib.error.HTTPError as exc:
        body = ""
        try:
            body = exc.read().decode("utf-8", errors="replace")[:200]
        except OSError as read_exc:
            body = f"(unreadable body: {read_exc})"
        return False, f"promote-apply HTTP {exc.code}: {body}"
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return False, f"promote-apply error: {exc}"


def _apply_builder(builder_name: str, binary: str, safe: dict[str, str],
                    variables: dict[str, Any],
                    *, card: Optional[DecisionCard] = None) -> tuple[bool, str]:
    """Build and run argv through a NAMED ``adk.wakes`` builder rather than
    ``str.format`` substitution — for a recipe whose free-text vars are a
    shell COMMAND that must never be treated as a format template. Every
    field is re-validated here with the same ``valid_payload``/``build_*_argv``
    the daemon's own ``/wakes`` routes apply: the card JSON on disk is
    attacker-writable, so trusting what was checked at raise time would defeat
    the point of checking again at apply time. ``safe`` already carries the
    ``_NAME_RE``-revalidated ``name``; every other field is read straight from
    ``variables`` (the card's own ``recipe_vars``, unmodified by any truncation
    — these two recipes deliberately never truncate command/every/cwd, because
    a truncated value here would silently register or apply a CUT command).
    """
    if builder_name == "ring_promote":
        if card is None:
            return False, "refused: card missing at apply time"
        return _apply_ring_promote(safe, card)

    from adk.wakes import build_add_argv, build_set_argv

    name = safe.get("name")
    if not name:
        return False, "refused: name missing at apply time"

    def _opt(field: str) -> Optional[str]:
        value = variables.get(field)
        # "" means the field was never supplied (see the recipes' `defaults`);
        # every genuinely-supplied value is non-empty, already enforced by
        # `valid_payload` at raise time.
        return value if isinstance(value, str) and value else None

    command = variables.get("command")
    if not isinstance(command, str) or not command:
        return False, "refused: command missing at apply time"
    every = _opt("every")
    cwd = _opt("cwd")
    timeout_raw = _opt("timeout")
    timeout: Optional[int] = None
    if timeout_raw is not None:
        try:
            timeout = int(timeout_raw)
        except ValueError:
            return False, "refused: timeout invalid at apply time"

    try:
        if builder_name == "wakes_add":
            if not every:
                return False, "refused: every missing at apply time"
            argv = build_add_argv(binary, name, command=command, every=every,
                                  timeout=timeout, cwd=cwd)
        elif builder_name == "wakes_set":
            argv = build_set_argv(binary, name, command=command, every=every,
                                  timeout=timeout, cwd=cwd)
        else:
            return False, f"refused: unknown builder {builder_name!r}"
    except ValueError as exc:
        return False, f"refused: {exc}"

    spoken = " ".join(argv[1:])
    try:
        done = subprocess.run(argv, capture_output=True, text=True,
                              encoding="utf-8", errors="replace",
                              creationflags=_CREATE_NO_WINDOW,
                              timeout=SYNC_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        return False, f"timeout after {int(SYNC_TIMEOUT_SECONDS)}s"
    return done.returncode == 0, f"{spoken} -> exit {done.returncode}"


def apply_answer(card: DecisionCard) -> tuple[bool, str]:
    """Turn a closed card's answer into the action it promised. ``(applied, why)``.

    NEVER raises: it is called from inside the store's state transition, and a
    failure to act must not undo an answer that is already recorded.
    """
    try:
        recipe_id = (getattr(card, "card_recipe", "") or "").strip()
        if not recipe_id:
            return False, ""
        recipe = CARD_RECIPES.get(recipe_id)
        if recipe is None:
            return False, f"refused: unknown card recipe {recipe_id!r}"
        steerback = recipe.get("steerback") or {}
        key = (card.answer or "").strip()
        if key not in steerback:
            return False, f"refused: {key!r} has no action on recipe {recipe_id}"
        template = steerback[key]
        if template is None:
            return True, "no-op"

        variables = getattr(card, "recipe_vars", None)
        if not isinstance(variables, dict):
            return False, "refused: no recipe vars on the card"
        # The card JSON on disk is writable by anything that can reach the card
        # directory, so the name that reaches an argv element is re-validated
        # HERE and not trusted from raise time.
        safe: dict[str, str] = {}
        for name in recipe.get("name_vars") or ():
            value = variables.get(name)
            if not isinstance(value, str) or not _NAME_RE.match(value):
                return False, f"refused: {name} name invalid at apply time"
            safe[name] = value

        if isinstance(template, str) and template.startswith(BUILDER_PREFIX):
            builder_name = template[len(BUILDER_PREFIX):]
            if builder_name in _NON_AWRISE_BUILDERS:
                return _apply_builder(builder_name, "", safe, variables, card=card)
            binary = resolve_bin()
            if not binary:
                return False, "refused: awrise binary not found"
            return _apply_builder(builder_name, binary, safe, variables, card=card)

        binary = resolve_bin()
        if not binary:
            return False, "refused: awrise binary not found"

        try:
            argv = [binary] + [str(part).format(**safe) for part in template[1:]]
        except (KeyError, IndexError) as exc:
            return False, f"refused: recipe argv names an unvalidated var ({exc})"
        spoken = " ".join([str(template[0])] + argv[1:])

        if key in (recipe.get("detach") or ()):
            proc = _detached(argv)
            return True, f"{spoken} started detached pid {proc.pid}"

        try:
            done = subprocess.run(argv, capture_output=True, text=True,
                                  encoding="utf-8", errors="replace",
                                  creationflags=_CREATE_NO_WINDOW,
                                  timeout=SYNC_TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired:
            return False, f"timeout after {int(SYNC_TIMEOUT_SECONDS)}s"
        return done.returncode == 0, f"{spoken} -> exit {done.returncode}"
    except Exception as exc:  # never propagate into a recorded answer
        return False, f"refused: {exc.__class__.__name__}: {exc}"


# ── self-test ──────────────────────────────────────────────────────────────────


def _self_test() -> int:
    """Each arm has a negative twin: the check is watched failing before it is trusted."""
    import json
    import tempfile
    from pathlib import Path

    from adk.decisions.store import DecisionStore

    failures: list[str] = []

    def check(name: str, condition: bool, detail: str = "") -> None:
        print(f"  {'ok  ' if condition else 'FAIL'} {name}{'' if condition else ' ' + detail}")
        if not condition:
            failures.append(name)

    def marker_bin(tmp: Path, marker: Path) -> str:
        """A fake producer CLI that records that it RAN. Its absence is the proof."""
        if os.name == "nt":
            script = tmp / "fake_awrise.cmd"
            script.write_text(
                "@echo off\r\n"
                f'echo ran %* > "{marker}"\r\n'
                "exit /b 0\r\n",
                encoding="utf-8")
        else:
            script = tmp / "fake_awrise.sh"
            script.write_text(
                "#!/bin/sh\n"
                f'echo "ran $*" > "{marker}"\n'
                "exit 0\n",
                encoding="utf-8")
            script.chmod(0o755)
        return str(script)

    real = CARD_RECIPES["wake-failed"]

    # (a) every option has an action entry — and a recipe that loses one is caught.
    check("every option key has a steerback entry", not _invariants("wake-failed", real))
    broken = {**real, "steerback": {**real["steerback"], "stray": ("awrise", "x")}}
    check("a steerback key with no option FAILS", bool(_invariants("broken", broken)))

    # (b) the default is one of the options.
    broken = {**real, "default_key": "nope"}
    check("a default that is not an option FAILS", bool(_invariants("broken", broken)))

    # (c) the default never spawns.
    broken = {**real, "steerback": {**real["steerback"], "keep": ("awrise", "disable")}}
    check("a default with an argv FAILS", bool(_invariants("broken", broken)))
    check("the real default maps to no argv", real["steerback"][real["default_key"]] is None)

    # (c2) a spawning recipe NAMES the entitlement its answer spends, and one
    # that forgets is refused — the card door cannot be a way around the route
    # door offering the same verb.
    check("the real recipe names its entitlement",
          recipe_entitlement("wake-failed") == "wakes:mutate",
          recipe_entitlement("wake-failed"))
    broken = {k: v for k, v in real.items() if k != "entitlement"}
    check("a spawning recipe with NO entitlement FAILS",
          any("entitlement" in problem for problem in _invariants("broken", broken)))
    check("an unknown recipe demands the unknown-recipe entitlement",
          recipe_entitlement("no-such-recipe") == UNKNOWN_RECIPE_ENTITLEMENT)
    CARD_RECIPES["_selftest-inert"] = {"steerback": {"a": None, "b": None}}
    try:
        check("a recipe that spawns nothing demands nothing",
              recipe_entitlement("_selftest-inert") == "")
    finally:
        CARD_RECIPES.pop("_selftest-inert", None)
    check("spawns_on is true only for the spawning choices",
          spawns_on("wake-failed", "run_now") and spawns_on("wake-failed", "disable")
          and not spawns_on("wake-failed", "keep")
          and not spawns_on("wake-failed", "not-an-option"))

    base = {"job": "nightly-sync", "first_failure_ts": "2026-09-18T05:00:01+00:00", "n": "3"}

    # (d) raise time refuses a name that could become an argument or a command.
    for bad in ("x; rm -rf /", "", "-name", "../x", "a b", "z" * 65):
        try:
            build_card("wake-failed", {**base, "job": bad})
            check(f"raise-time refuses job {bad!r}", False, "it was accepted")
        except CardRecipeError:
            check(f"raise-time refuses job {bad!r}", True)
    try:
        good = build_card("wake-failed", base)
        check("raise-time accepts a real job name", good.title.startswith("Wake 'nightly-sync'"))
        check("the card carries a streak-scoped dedupe key",
              good.dedupe_key == "awrise:wake-failed:nightly-sync:2026-09-18T05:00:01+00:00",
              good.dedupe_key)
    except CardRecipeError as exc:
        check("raise-time accepts a real job name", False, str(exc))
    try:
        build_card("wake-failed", {"job": "nightly-sync"})
        check("missing required vars are refused", False, "it was accepted")
    except CardRecipeError as exc:
        check("missing required vars are refused", "needs" in str(exc), str(exc))

    with tempfile.TemporaryDirectory() as raw_tmp:
        tmp = Path(raw_tmp)
        marker = tmp / "ran.txt"
        os.environ["AWRISE_BIN"] = marker_bin(tmp, marker)

        # (e) apply time refuses an on-disk name the raise-time check never saw.
        for bad in ("x; rm -rf /", "", "-name", 17):
            card = build_card("wake-failed", base)
            card.answer = "disable"
            card.recipe_vars = {**card.recipe_vars, "job": bad}
            applied, why = apply_answer(card)
            check(f"apply-time refuses job {bad!r}",
                  not applied and "invalid at apply time" in why, why)
        check("nothing was spawned by any refusal", not marker.exists())

        # The positive twin: the same path DOES spawn when the name is sound.
        card = build_card("wake-failed", base)
        card.answer = "disable"
        applied, why = apply_answer(card)
        check("a sound name runs the action", applied and "exit 0" in why, why)
        check("the fake producer really ran", marker.exists())
        if marker.exists():
            recorded = marker.read_text(encoding="utf-8", errors="replace")
            check("the action named the job", "nightly-sync" in recorded, recorded.strip())
            marker.unlink()

        # keep is a no-op, and that is asserted rather than assumed.
        card = build_card("wake-failed", base)
        card.answer = "keep"
        applied, why = apply_answer(card)
        check("keep applies nothing", applied and why == "no-op", why)
        check("keep spawned nothing", not marker.exists())

        # (f) a binary that is not a file refuses, and does not spawn.
        os.environ["AWRISE_BIN"] = str(tmp / "there-is-no-such-file")
        card = build_card("wake-failed", base)
        card.answer = "disable"
        applied, why = apply_answer(card)
        check("a missing binary refuses", not applied and "not found" in why, why)
        check("a missing binary spawned nothing", not marker.exists())
        os.environ["AWRISE_BIN"] = marker_bin(tmp, marker)

        # (f2) wakes-add / wakes-set-command: the BUILDER path (a card whose
        # free-text vars are a shell command, not a name — the class the
        # security fix of 2026-09-19 added).
        check("wakes-add names its stricter entitlement",
              recipe_entitlement("wakes-add") == "wakes:create",
              recipe_entitlement("wakes-add"))
        check("wakes-set-command names its stricter entitlement",
              recipe_entitlement("wakes-set-command") == "wakes:create",
              recipe_entitlement("wakes-set-command"))
        check("spawns_on is true only for the spawning choice on wakes-add",
              spawns_on("wakes-add", "create") and not spawns_on("wakes-add", "deny"))

        add_vars = {"name": "selftest-job", "command": "echo hi {braces} $(nope)", "every": "5m"}
        card = build_card("wakes-add", add_vars)
        check("wakes-add default is 'deny'", card.default_key == "deny", card.default_key)
        card.answer = "create"
        applied, why = apply_answer(card)
        check("wakes-add 'create' runs the builder", applied and "exit 0" in why, why)
        check("the fake producer really ran the add", marker.exists())
        if marker.exists():
            recorded = marker.read_text(encoding="utf-8", errors="replace")
            check("the command reached argv WITH ITS BRACES INTACT",
                  "echo hi {braces} $(nope)" in recorded, recorded.strip())
            marker.unlink()

        card = build_card("wakes-add", add_vars)
        card.answer = "deny"
        applied, why = apply_answer(card)
        check("wakes-add 'deny' is a no-op", applied and why == "no-op", why)
        check("wakes-add 'deny' spawned nothing", not marker.exists())

        # apply-time re-validation: the card on disk is attacker-writable, and
        # this is the promise this file documents for it — checked again here,
        # not trusted from what raise-time already checked.
        for bad_field, bad_value, needle in (
            ("command", "echo hi\x00rm -rf /", "invalid or oversized command"),
            ("name", "-name", "name invalid at apply time"),
        ):
            card = build_card("wakes-add", add_vars)
            card.answer = "create"
            card.recipe_vars = {**card.recipe_vars, bad_field: bad_value}
            applied, why = apply_answer(card)
            check(f"apply-time refuses a tampered {bad_field}", not applied and needle in why, why)
        check("nothing was spawned by any wakes-add refusal", not marker.exists())

        set_vars = {"name": "selftest-job", "command": "python sync.py --flag={x}"}
        card = build_card("wakes-set-command", set_vars)
        card.answer = "apply"
        applied, why = apply_answer(card)
        check("wakes-set-command 'apply' runs the builder", applied and "exit 0" in why, why)
        if marker.exists():
            recorded = marker.read_text(encoding="utf-8", errors="replace")
            check("the new command reached argv intact",
                  "python sync.py --flag={x}" in recorded, recorded.strip())
            marker.unlink()

        # (g)/(h) dedupe: one streak, one card — even after the first is CLOSED.
        os.environ["AITHER_DECISIONS_DIR"] = str(tmp / "cards")
        os.environ["AITHER_STEER_DIR"] = str(tmp / "steer")
        store = DecisionStore(tmp / "cards")
        first = store.create(build_card("wake-failed", base))
        again = store.create(build_card("wake-failed", base))
        check("a repeat raise returns the first card", again.id == first.id,
              f"{first.id} vs {again.id}")
        check("a repeat raise writes no second file",
              len(list((tmp / "cards").glob("d-*.json"))) == 1)
        store.answer(first.id, "keep", via="selftest", deliver=False)
        third = store.create(build_card("wake-failed", base))
        check("an ANSWERED streak is not re-raised", third.id == first.id,
              f"{first.id} vs {third.id}")
        check("an answered repeat writes no second file",
              len(list((tmp / "cards").glob("d-*.json"))) == 1)

        shifted = {**base, "first_failure_ts": "2026-09-18T06:00:01+00:00"}
        fourth = store.create(build_card("wake-failed", shifted))
        check("a new streak after a CLOSED card does raise a new card",
              fourth.id != first.id)
        fifth = store.create(build_card(
            "wake-failed", {**base, "first_failure_ts": "2026-09-18T07:00:01+00:00"}))
        check("a second OPEN card for the same job is refused", fifth.id == fourth.id,
              f"{fourth.id} vs {fifth.id}")

        # (i) wake-proposal: diagnose-first proposal card invariants and dedupe.
        prop_vars = {
            "job": "nightly-sync",
            "root_cause": "endpoint /v1/usage/fleet removed in router v2",
            "proposal": "switch wake URL to /api/router/usage and verify 200",
            "tried": "probed :8126 (404) and :8150 (200)",
            "first_failure_ts": "2026-12-10T05:00:00+00:00",
            "n": "3",
        }
        check("wake-proposal names wakes:mutate entitlement",
              recipe_entitlement("wake-proposal") == "wakes:mutate",
              recipe_entitlement("wake-proposal"))
        pcard = build_card("wake-proposal", prop_vars)
        check("wake-proposal default is snooze (no-op)",
              pcard.default_key == "snooze" and not spawns_on("wake-proposal", "snooze"),
              pcard.default_key)
        check("wake-proposal title names proposal", "Proposal" in pcard.title, pcard.title)
        pcard.answer = "snooze"
        applied, why = apply_answer(pcard)
        check("wake-proposal snooze applies nothing", applied and why == "no-op", why)
        p1 = store.create(build_card("wake-proposal", prop_vars))
        p2 = store.create(build_card("wake-proposal", {
            **prop_vars, "first_failure_ts": "2026-12-10T06:00:00+00:00",
        }))
        check("only one open wake-proposal per job", p2.id == p1.id, f"{p1.id} vs {p2.id}")

        # The recorded answer really becomes an action, on a card with NO session.
        marker.unlink(missing_ok=True)
        answered = store.answer(fourth.id, "disable", via="selftest", deliver=True)
        check("a sessionless card still runs its action", marker.exists())
        check("the outcome is recorded on the card",
              any("Steerback" in n.text for n in answered.notes),
              json.dumps([n.text for n in answered.notes]))

        # (j) ring-promote: Decision Card gated ring promotion (HTTP builder, no awrise bin).
        import http.server
        import threading

        check("ring-promote names fleet:promote entitlement",
              recipe_entitlement("ring-promote") == "fleet:promote",
              recipe_entitlement("ring-promote"))
        check("spawns_on is true only for approve on ring-promote",
              spawns_on("ring-promote", "approve") and not spawns_on("ring-promote", "deny"))
        rp_vars = {
            "source_ring": "staging",
            "target_ring": "prod",
            "promotion_id": "prom-selftest-1",
            "ui_sha": "abc1234",
        }
        rp_card = build_card("ring-promote", rp_vars)
        check("ring-promote default is deny", rp_card.default_key == "deny", rp_card.default_key)
        rp_card.answer = "deny"
        applied, why = apply_answer(rp_card)
        check("ring-promote deny is a no-op", applied and why == "no-op", why)

        received: list[dict[str, Any]] = []

        class _PromoteHandler(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length") or "0")
                raw = self.rfile.read(length).decode("utf-8", errors="replace")
                received.append({
                    "path": self.path,
                    "auth": self.headers.get("Authorization", ""),
                    "body": json.loads(raw) if raw else {},
                })
                self.send_response(202)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"ok":true,"status":"running"}')

            def log_message(self, fmt: str, *args: Any) -> None:
                return

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _PromoteHandler)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        prev_url = os.environ.get("AITHER_HARNESS_URL")
        prev_tok = os.environ.get("AITHER_HARNESS_TOKEN")
        prev_awrise = os.environ.get("AWRISE_BIN")
        try:
            os.environ["AITHER_HARNESS_URL"] = f"http://127.0.0.1:{srv.server_address[1]}"
            os.environ["AITHER_HARNESS_TOKEN"] = "selftest-harness-token"
            # Prove ring-promote bypasses resolve_bin() (awrise not required).
            os.environ["AWRISE_BIN"] = str(tmp / "nonexistent-awrise")

            tampered = build_card("ring-promote", rp_vars)
            tampered.id = "d-tamper"
            tampered.answer = "approve"
            tampered.recipe_vars = {**tampered.recipe_vars, "target_ring": "dev"}
            applied, why = apply_answer(tampered)
            check("ring-promote refuses invalid transition at apply time",
                  not applied and "invalid ring transition" in why, why)
            check("tampered transition made no HTTP call", len(received) == 0)

            good_rp = build_card("ring-promote", rp_vars)
            good_rp.id = "d-rp1"
            good_rp.answer = "approve"
            applied, why = apply_answer(good_rp)
            check("ring-promote approve posts to /ops/fleet/promote-apply",
                  applied and "HTTP 202" in why and len(received) == 1, why)
            if received:
                req_rec = received[0]
                check("promote-apply payload carries async=true and card_id",
                      req_rec["path"] == "/ops/fleet/promote-apply"
                      and req_rec["auth"] == "Bearer selftest-harness-token"
                      and req_rec["body"].get("async") is True
                      and req_rec["body"].get("card_id") == "d-rp1"
                      and req_rec["body"].get("source") == "staging"
                      and req_rec["body"].get("target") == "prod",
                      repr(req_rec))
        finally:
            srv.shutdown()
            srv.server_close()
            if prev_url is None:
                os.environ.pop("AITHER_HARNESS_URL", None)
            else:
                os.environ["AITHER_HARNESS_URL"] = prev_url
            if prev_tok is None:
                os.environ.pop("AITHER_HARNESS_TOKEN", None)
            else:
                os.environ["AITHER_HARNESS_TOKEN"] = prev_tok
            if prev_awrise is not None:
                os.environ["AWRISE_BIN"] = prev_awrise

    print()
    if failures:
        print(f"card-recipes self-test FAILED - {len(failures)}: {', '.join(failures)}")
        return 1
    print("card-recipes self-test passed - one streak one card, and the default never spawns")
    return 0


if __name__ == "__main__":
    if "--self-test" in sys.argv[1:]:
        raise SystemExit(_self_test())
    print("card recipes: " + ", ".join(recipe_ids()))
    problems = check_all()
    for problem in problems:
        print(f"  BROKEN {problem}", file=sys.stderr)
    raise SystemExit(1 if problems else 0)
