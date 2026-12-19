"""``/kvholder/*`` on the harness daemon: the KV relay on this host, for the MCP gateway.

The relay's owner routes are loopback + master token, so a caller in a container (the MCP
gateway) cannot reach them. These routes run in the daemon, on the relay host, and call
:mod:`adk.kvholder_mesh` there; the master token never leaves this machine.

Who may do what:

* ``GET /kvholder/status`` -- any principal the daemon authenticates and scopes here.
* ``POST /kvholder/{pending,join,elastic}`` -- the OWNER only: the daemon's own owner
  principal (the root bearer, a local caller), or a request carrying the gateway's
  Ed25519 owner assertion (:mod:`adk.harnesses.owner_steer`, target ``kvholder``) over the
  exact action text. A scoped ``agent`` token alone is a transport, never authority.

No response carries a token: a mesh holder collects its join token from the relay, and
``elastic`` hands tokens straight to the launcher.
"""

import json
import math

from adk.harnesses.owner_steer import OWNER_ASSERTION_FIELD

#: The assertion's ``to``: a kvholder assertion can never steer a session, and back.
TARGET = "kvholder"
ACTIONS = ("pending", "join", "elastic")


def parse_action(body, action, principal_plan, verifier, target=TARGET):
    """``(args, error)``: the action's arguments if the caller may run it, else an error.

    ``body`` is ``{"id", "actor", "payload": {"text": json, "owner_assertion"?}}``; the
    text is ``{"action": ..., **args}`` and its action must equal the route's. ``target``
    is the assertion's ``to`` (adk.harnesses.posture_routes reuses this with ``posture``).
    """
    if not isinstance(body, dict):
        return None, "body must be an object"
    payload = body.get("payload")
    text = payload.get("text") if isinstance(payload, dict) else None
    if not isinstance(text, str):
        return None, "payload.text must be the action as JSON"
    if principal_plan != "owner":
        if verifier is None:
            return None, "owner only (this daemon pins no owner key)"
        if not isinstance(payload.get(OWNER_ASSERTION_FIELD), dict):
            return None, "owner only"
        actor = body.get("actor") or {}
        if not (isinstance(actor, dict) and actor.get("kind") == "human"):
            return None, "owner only"
        ok, why = verifier.verify(body, target)
        if not ok:
            return None, f"owner only ({why})"
    try:
        args = json.loads(text)
    except ValueError:
        return None, "payload.text is not JSON"
    if not isinstance(args, dict) or args.get("action") != action:
        return None, "the signed action does not match the route"
    return args, ""


def _parse_int_arg(
    val, name: str, default: int, *, minimum: int = 1, maximum: int | None = None
) -> int:
    if val is None:
        return default
    if isinstance(val, bool):
        raise ValueError(f"{name} must be an integer, not boolean")
    if isinstance(val, int):
        num = val
    elif isinstance(val, float):
        if not math.isfinite(val) or not val.is_integer():
            raise ValueError(f"{name} must be a finite integer")
        num = int(val)
    elif isinstance(val, str):
        s = val.strip()
        if not s:
            raise ValueError(f"{name} must be an integer")
        try:
            num = int(s)
        except ValueError as exc:
            raise ValueError(f"{name} must be an integer") from exc
    else:
        raise ValueError(f"{name} must be an integer")
    if num < minimum:
        raise ValueError(f"{name} must be >= {minimum}")
    if maximum is not None and num > maximum:
        raise ValueError(f"{name} must be <= {maximum}")
    return num


def _parse_str_arg(val, name: str, default: str) -> str:
    if val is None:
        return default
    if not isinstance(val, str):
        raise ValueError(f"{name} must be a string")
    return val or default


def validate_action_args(action: str, args: dict) -> dict:
    """Validate and normalize parsed action args; raises ValueError on bad types/values."""
    if action == "pending":
        return {}
    if action == "join":
        code = args.get("code")
        if code is not None and not isinstance(code, str):
            raise ValueError("code must be a string")
        decision = args.get("decision")
        if decision is not None and not isinstance(decision, str):
            raise ValueError("decision must be a string")
        return {"code": code or "", "approve": decision != "deny"}
    count = _parse_int_arg(args.get("count"), "count", 1, minimum=1, maximum=16)
    minutes = _parse_int_arg(args.get("minutes"), "minutes", 30, minimum=1)
    max_mb = _parse_int_arg(args.get("max_mb"), "max_mb", 4096, minimum=1)
    workflow = _parse_str_arg(args.get("workflow"), "workflow", "kvholder-runner.yml")
    ref = _parse_str_arg(args.get("ref"), "ref", "develop")
    dry_run_raw = args.get("dry_run", True)
    if dry_run_raw is not None and not isinstance(dry_run_raw, bool):
        raise ValueError("dry_run must be a boolean")
    return {
        "count": count,
        "minutes": minutes,
        "max_mb": max_mb,
        "workflow": workflow,
        "ref": ref,
        "dry_run": dry_run_raw is not False,
    }


def run_action(action, args):
    from adk import kvholder_mesh as mesh

    clean = validate_action_args(action, args)
    if action == "pending":
        return {"pending": mesh.pending()}
    if action == "join":
        return mesh.decide(clean["code"], clean["approve"])
    return mesh.elastic(
        count=clean["count"],
        minutes=clean["minutes"],
        max_mb=clean["max_mb"],
        workflow=clean["workflow"],
        ref=clean["ref"],
        dry_run=clean["dry_run"],
    )


def mount(app, auth, verifier) -> None:
    """Add the routes to the daemon's FastAPI ``app`` (``auth`` = its bearer dependency)."""
    from fastapi import Body, Depends, HTTPException

    @app.get("/kvholder/status")
    def kvholder_status(principal=Depends(auth)):
        from adk import kvholder_mesh as mesh

        try:
            return mesh.status()
        except (OSError, RuntimeError) as e:
            return {"error": str(e)}

    @app.post("/kvholder/{action}")
    def kvholder_action(action: str, body: dict = Body(...), principal=Depends(auth)):
        if action not in ACTIONS:
            raise HTTPException(status_code=404, detail="no such kvholder action")
        args, error = parse_action(body, action, getattr(principal, "plan", ""), verifier)
        if error:
            raise HTTPException(status_code=403, detail=error)
        try:
            validate_action_args(action, args)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e
        try:
            return run_action(action, args)
        except (OSError, RuntimeError, ValueError) as e:
            return {"error": str(e)}
