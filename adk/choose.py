"""adk.choose -- one call for a bounded decision, and one call to teach it.

    from adk.choose import decide, outcome
    d = decide("router", "kind:code,len:long", options=["fast", "deep"])
    ...run the branch d.answer picked, then verify fresh state...
    outcome(d.decision_id, reward=+1.0 if it_worked else -1.0)

`decide` asks the AitherOS decision door (the world model's `/decide`) for a
choice / score / yesno. The door answers from what it has LEARNED about this fork
when it can (microseconds, no model call), from a local model when it cannot,
and says which it did (`source`) with a confidence that means something.
`outcome` is the half the door lives on: it turns the decision you just acted on
into training signal, so the next identical state is answered from evidence.

Endpoint: AITHER_DECIDE_URL (default https://127.0.0.1:8197, the in-fleet door;
set it to your gateway's https://.../v1 when calling from outside). Domains are
namespaced `decide.<fork>` automatically.

**No door? There is a local backend.** With the optional package `awdecide`
installed (`pip install "awdk[decide]"`) `decide`, `decide_batch`, `outcome` and
`teach` are answered IN-PROCESS -- same evidence-then-model ladder, same
learning from outcomes, a sqlite ledger at awdecide's own default path
(`AWDECIDE_DB`), and an optional brain from `AWDECIDE_LLM_URL` +
`AWDECIDE_LLM_MODEL`. A local answer always says so: `source` is
`local:<backend>` (`local:evidence`, `local:chat`, `local:none`), never plain
`engine`/`llm`, so a caller can always tell it did not come from the door.

It engages when you named no door and the default one is unreachable, or when
you set `AITHER_DECIDE_URL=local` (which skips the network entirely). If you
NAMED a door, an outage stays an outage -- you are owed an honest error, not a
quietly different answer; `AITHER_DECIDE_LOCAL=1` overrides that, `=0` disables
the local backend outright. Without `awdecide` the behaviour is unchanged:
`DecideUnavailableError`, whose message now names the fix.

**Context travels with the decision.** `decide(..., caller=, metadata=)` (and
`decide_batch`) carry who asked and from where -- `session_id`, `turn_id`,
`request_id`, `parent_id`, or anything else. At the door it rides as body
`metadata`; on the local backend it lands in awdecide's DecisionRecord side table
(`awdecide.record.attach`) with the rung that answered and the latency, so the
outcome can later be joined back to the turn that made the call. Recording it
never fails a decision.
"""

from __future__ import annotations

import json
import os
import re
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

DEFAULT_URL = "https://127.0.0.1:8197"


class DecideUnavailableError(RuntimeError):
    """The door did not answer. Callers fall back to their own default branch;
    they must not treat this as a decision."""


@dataclass
class Decision:
    decision_id: str
    answer: Any
    confidence: float
    source: str
    learned_from: int = 0
    latency_ms: float = 0.0
    alternatives: List[Dict[str, Any]] = field(default_factory=list)
    raw: Dict[str, Any] = field(default_factory=dict)

    @property
    def learned(self) -> bool:
        """Answered from resolved outcomes rather than a model -- at the door
        (`engine`) or in-process (`local:evidence`)."""
        return self.source == "engine" or self.source == "local:evidence"


def _url() -> str:
    return os.environ.get("AITHER_DECIDE_URL", DEFAULT_URL).rstrip("/")


def _is_strict_loopback_https(url: str) -> bool:
    try:
        parsed = urllib.parse.urlparse(url)
        _ = parsed.port  # fail closed on malformed ports
    except ValueError:
        return False
    if parsed.scheme.lower() != "https":
        return False
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    return host in ("127.0.0.1", "localhost", "::1")


def _ctx(url: str) -> Optional[ssl.SSLContext]:
    try:
        parsed = urllib.parse.urlparse(url)
        _ = parsed.port
    except ValueError:
        return ssl.create_default_context()
    if parsed.scheme.lower() != "https":
        return None
    verify: Any = True
    try:
        from adk._tls import tls_verify

        verify = tls_verify()
    except Exception:  # noqa: BLE001
        flag = (os.environ.get("AITHER_TLS_VERIFY") or "true").strip().lower()
        verify = False if flag in ("false", "0", "no", "off") else True
    if verify is False:
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        return ctx
    ctx = ssl.create_default_context()
    # AITHER_DECIDE_CA scopes the internal CA to this client: a process-wide SSL_CERT_FILE
    # pointed at the 2-cert fleet chain would break every public https call beside it.
    bundle = (
        os.environ.get("AITHER_DECIDE_CA")
        or (verify if isinstance(verify, str) else None)
        or os.environ.get("SSL_CERT_FILE")
        or os.environ.get("REQUESTS_CA_BUNDLE")
    )
    if bundle and os.path.isfile(bundle):
        ctx.load_verify_locations(bundle)
    elif _is_strict_loopback_https(url):
        # the in-fleet door serves the internal CA; a loopback caller without the
        # bundle still gets an encrypted hop, not a refusal
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    return ctx


def _post(path: str, body: Dict[str, Any], timeout: float = 30.0) -> Dict[str, Any]:
    url = _url()
    headers = {"Content-Type": "application/json"}
    tok = os.environ.get("AITHER_DECIDE_TOKEN") or os.environ.get("AITHER_WM_INTERNAL_TOKEN")
    if tok:
        headers["X-WM-Token"] = tok
        headers["Authorization"] = f"Bearer {tok}"
    req = urllib.request.Request(
        url + path, data=json.dumps(body).encode("utf-8"), headers=headers, method="POST"
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=_ctx(url)) as r:
            return json.loads(r.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "replace")[:300]
        if e.code == 422:
            raise ValueError(f"decide refused the request: {detail}") from None
        raise DecideUnavailableError(f"decide door HTTP {e.code}: {detail}") from None
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise DecideUnavailableError(f"decide door unreachable at {url}: {e}") from None


# --------------------------------------------------------------------- node
# The node decider (the awnode node door) answers cheap decisions on
# THIS box with the small model it already runs, and abstains below its confidence
# floor. Owner opt-in only: {"enabled": true} in ~/.aither/node-decider.json or
# AITHER_NODE_DECIDER=1 -- the same switch the node door reads. When it is on and no
# door was named, decide()/decide_batch() ask the node first (route=node: answer or
# abstain, never a second fleet call from the node) and send only what it abstained on
# down the usual path. Every node attempt lands in the node's route log, which is what
# `GET /decide/route/stats` reports as the offload share. AITHER_DECIDE_NODE=0 skips it.
NODE_DOOR_PORT = 8298
_TRUTHY = ("1", "true", "yes", "on")


def _node_cfg() -> Dict[str, Any]:
    path = Path(os.environ.get("AITHER_HOME") or Path.home() / ".aither") / "node-decider.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _node_door() -> str:
    """The node decider's loopback door when the owner opted in here, else ''."""
    flag = os.environ.get("AITHER_DECIDE_NODE", "").strip().lower()
    if flag in ("0", "off", "no", "false", "never") or _raw_url():
        return ""  # a NAMED door is a promise about who answers; keep it
    cfg = _node_cfg()
    env_on = os.environ.get("AITHER_NODE_DECIDER", "").strip().lower() in _TRUTHY
    if not (env_on or cfg.get("enabled") is True):
        return ""
    try:
        port = int(os.environ.get("AITHER_NODE_DECIDER_PORT") or cfg.get("port") or NODE_DOOR_PORT)
    except (TypeError, ValueError):
        port = NODE_DOOR_PORT
    return f"http://127.0.0.1:{port}"


def _node_post(path: str, body: Dict[str, Any], timeout: float) -> Optional[Dict[str, Any]]:
    """POST to the node door; None when it is off, down, or abstained (any non-200)."""
    door = _node_door()
    if not door:
        return None
    req = urllib.request.Request(
        door + path,
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8") or "{}")
    except (urllib.error.URLError, OSError, ValueError):
        return None  # 502 = the node abstained; refused/timeout = no node here


def _node_timeout(timeout: float) -> float:
    try:
        cap = float(os.environ.get("AITHER_DECIDE_NODE_TIMEOUT_S", "10"))
    except ValueError:
        cap = 10.0
    return max(0.5, min(timeout, cap))


def _domain(fork: str) -> str:
    fork = fork.strip()
    return fork if fork.startswith("decide.") else f"decide.{fork}"


def _shape(d: Dict[str, Any]) -> Decision:
    return Decision(
        decision_id=str(d.get("decision_id", "")),
        answer=d.get("answer"),
        confidence=float(d.get("confidence", 0.0) or 0.0),
        source=str(d.get("source", "none")),
        learned_from=int(d.get("learned_from", 0) or 0),
        latency_ms=float(d.get("latency_ms", 0.0) or 0.0),
        alternatives=list(d.get("alternatives") or []),
        raw=d,
    )


# --------------------------------------------------------------------- local
# The door is one implementation of this contract; `awdecide` is another, small
# enough to run in this process. Everything below is inert until a local answer
# is actually needed -- importing this module never imports awdecide.

LOCAL = "local"
_INSTALL_HINT = 'no local decision backend either: pip install "awdk[decide]"'
_MULTI_IS_DOOR_ONLY = (
    "decide_multi needs the door: it keys N questions on ONE descriptor of the "
    "context and shares a single brain prompt, which the local backend cannot "
    "do (it would be N calls under N keys). Locally use decide() or decide_batch()"
)
_EVIDENCE_N = re.compile(r"evidence:\s*(\d+)\s+resolved")
# decision ids answered locally in THIS process, so outcome() routes them back
# to the ledger that issued them. Bounded: past the cap the door is tried first
# and the local ledger is still reached through the normal fallback.
_LOCAL_IDS: Set[str] = set()
_LOCAL_IDS_MAX = 4096


def _import_awdecide() -> Optional[Tuple[Any, Any]]:
    """The one guarded, lazy import point for the local backend.

    Returns `(mcp, ledger)` from awdecide, or None when it is not installed.
    Tests replace this function to simulate either."""
    try:
        from awdecide import ledger as ledger_mod
        from awdecide import mcp as mcp_mod
    except ImportError:
        return None
    return mcp_mod, ledger_mod


def _import_record() -> Any:
    """awdecide.record (the DecisionRecord side table), or None when the installed
    awdecide predates it. Tests replace this function."""
    try:
        from awdecide import record as record_mod
    except ImportError:
        return None
    return record_mod if hasattr(record_mod, "attach") else None


def _meta(caller: str, metadata: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Who asked, and from where. `caller` defaults to AITHER_DECIDE_CALLER, then
    "adk.choose"; every other key is the caller's own (session_id, turn_id, ...)."""
    m = {str(k): v for k, v in (metadata or {}).items() if v is not None}
    m.setdefault("caller", caller or os.environ.get("AITHER_DECIDE_CALLER") or "adk.choose")
    return m


def _attach_local(loop: Any, d: "Decision", body: Dict[str, Any]) -> None:
    """Land the context of a LOCAL decision in the ledger it was recorded in.
    The rung is awdecide's own backend name; fail-open, a decision is never lost
    to its context."""
    if not d.decision_id:
        return
    rec = _import_record()
    if rec is None:
        return
    ctx: Dict[str, Any] = dict(body.get("metadata") or {})
    ctx.setdefault("state_text", body.get("state"))
    if body.get("options") is not None:
        ctx.setdefault("options", body.get("options"))
    ctx["rung"] = str(d.raw.get("backend") or d.source.split(":", 1)[-1])
    ctx["latency_ms"] = d.latency_ms
    try:
        rec.attach(loop.ledger._con, d.decision_id, **ctx)
    except Exception as e:  # noqa: BLE001 -- the decision stands without its context
        d.raw["record_error"] = f"{type(e).__name__}: {e}"[:200]


def _raw_url() -> str:
    return os.environ.get("AITHER_DECIDE_URL", "").strip()


def _local_only() -> bool:
    """AITHER_DECIDE_URL=local -- answer here, never touch the network."""
    return _raw_url().lower() == LOCAL


def _local_allowed() -> bool:
    """May a door outage fall through to the local backend?"""
    flag = os.environ.get("AITHER_DECIDE_LOCAL", "").strip().lower()
    if flag in ("0", "off", "no", "false", "never"):
        return False
    if flag in ("1", "on", "yes", "true", "always"):
        return True
    return not _raw_url()


def _local_loop(door_down: Optional[Exception] = None) -> Tuple[Any, Any]:
    """`(mcp, Loop)` -- a FRESH Loop per call, because its sqlite connection
    must not be shared across threads. The caller closes the ledger."""
    mods = _import_awdecide()
    if mods is None:
        raise DecideUnavailableError(f"{door_down}; {_INSTALL_HINT}" if door_down
                                     else _INSTALL_HINT) from None
    mcp_mod, ledger_mod = mods
    db = os.environ.get("AWDECIDE_DB")
    return mcp_mod, mcp_mod.build_loop(Path(db) if db else ledger_mod.DEFAULT_DB)


def _local_args(fork: str, body: Dict[str, Any]) -> Dict[str, Any]:
    """This client's vocabulary in awdecide's terms. The mapping (yesno -> bool,
    decision_id <- id, answer <- value, source <- backend) is awdecide's own
    `mcp.call`; only the argument names are ours."""
    return {
        "fork": _domain(fork),
        "state": body.get("state", ""),
        "kind": body.get("kind", "choice"),
        "options": body.get("options"),
        "question": body.get("question", ""),
        "min_confidence": body.get("min_confidence", 0.0),
    }


def _shape_local(a: Dict[str, Any]) -> Decision:
    """An awdecide answer as a Decision. An undecided answer is `answer=None`,
    confidence 0.0, source `local:none` -- never a guess."""
    decided = bool(a.get("decided"))
    learned_from = 0
    for reason in a.get("reasons") or []:
        hit = _EVIDENCE_N.search(str(reason))
        if hit:
            learned_from = int(hit.group(1))
    probs = dict(a.get("probabilities") or {})
    d = Decision(
        decision_id=str(a.get("decision_id") or ""),
        answer=a.get("answer") if decided else None,
        confidence=float(a.get("confidence") or 0.0) if decided else 0.0,
        source=f"local:{a.get('source') or 'none'}" if decided else "local:none",
        learned_from=learned_from,
        alternatives=[{"answer": k, "value": v}
                      for k, v in sorted(probs.items(), key=lambda kv: -kv[1])],
        raw=a,
    )
    if d.decision_id:
        if len(_LOCAL_IDS) >= _LOCAL_IDS_MAX:
            _LOCAL_IDS.clear()
        _LOCAL_IDS.add(d.decision_id)
    return d


def _local_one(mcp_mod: Any, loop: Any, fork: str, body: Dict[str, Any]) -> Decision:
    t0 = time.perf_counter()
    d = _shape_local(mcp_mod.call(loop, "decide", _local_args(fork, body)))
    d.latency_ms = round((time.perf_counter() - t0) * 1000, 3)
    _attach_local(loop, d, body)
    return d


def _local_decide(fork: str, body: Dict[str, Any], down: Optional[Exception] = None) -> Decision:
    mcp_mod, loop = _local_loop(down)
    try:
        return _local_one(mcp_mod, loop, fork, body)
    finally:
        loop.ledger.close()


def _local_batch(
    fork: str, items: Sequence[Dict[str, Any]], down: Optional[Exception] = None
) -> List[Decision]:
    """One Loop, one connection, one thread; order preserved."""
    mcp_mod, loop = _local_loop(down)
    try:
        return [_local_one(mcp_mod, loop, str(it.get("fork") or fork), dict(it))
                for it in items]
    finally:
        loop.ledger.close()


def _local_outcome(
    decision_id: str, reward: float, down: Optional[Exception] = None
) -> Dict[str, Any]:
    """Route to `Loop.resolve`. An id the ledger never issued raises ValueError,
    the same way the door's 422 does."""
    mcp_mod, loop = _local_loop(down)
    try:
        return mcp_mod.call(loop, "decide_outcome",
                            {"decision_id": decision_id, "correct": float(reward) > 0})
    finally:
        loop.ledger.close()


def _local_teach(
    fork: str, state: str, answer: Any, reward: float, down: Optional[Exception] = None
) -> Dict[str, Any]:
    mcp_mod, loop = _local_loop(down)
    try:
        return mcp_mod.call(loop, "decide_teach", {"fork": _domain(fork), "state": state,
                                                   "value": str(answer),
                                                   "correct": float(reward) > 0})
    finally:
        loop.ledger.close()


def decide(
    fork: str,
    state: str,
    *,
    options: Optional[Sequence[Any]] = None,
    kind: str = "choice",
    question: str = "",
    min_confidence: float = 0.0,
    timeout: float = 30.0,
    caller: str = "",
    metadata: Optional[Dict[str, Any]] = None,
) -> Decision:
    """Ask the door. `state` must be a STABLE descriptor of the situation at this
    fork (same situation -> same string); that is what lets it learn.

    `caller` / `metadata` (session_id, turn_id, request_id, parent_id, ...) are
    recorded WITH the decision -- see the module docstring -- never used to answer it."""
    body = {
        "domain": _domain(fork),
        "state": state,
        "kind": kind,
        "question": question,
        "min_confidence": min_confidence,
        "metadata": _meta(caller, metadata),
    }
    if options is not None:
        body["options"] = [str(o) if kind != "score" or options else o for o in options]
    if _local_only():
        return _local_decide(fork, body)
    node = _node_post("/decide", {**body, "route": "node"}, _node_timeout(timeout))
    if node and "answer" in node:
        return _shape(node)
    try:
        return _shape(_post("/decide", body, timeout))
    except DecideUnavailableError as down:
        if not _local_allowed():
            raise
        return _local_decide(fork, body, down)


def decide_batch(
    fork: str,
    items: Sequence[Dict[str, Any]],
    *,
    timeout: float = 60.0,
    caller: str = "",
    metadata: Optional[Dict[str, Any]] = None,
) -> List[Decision]:
    """Several decisions in one round trip. Each item: {state, options?, kind?,
    question?, min_confidence?, metadata?}. Order is preserved. `caller` and
    `metadata` apply to every item; an item's own `metadata` wins per key."""
    items = [
        dict(it, metadata=_meta(caller, {**(metadata or {}), **(it.get("metadata") or {})}))
        for it in items
    ]
    payload = [
        {
            "domain": _domain(str(it.get("fork") or fork)),
            "state": it["state"],
            "kind": it.get("kind", "choice"),
            "options": it.get("options"),
            "question": it.get("question", ""),
            "min_confidence": it.get("min_confidence", 0.0),
            "metadata": it["metadata"],
        }
        for it in items
    ]
    if _local_only():
        return _local_batch(fork, items)
    # The node answers what it is sure of; only the rest makes the usual trip.
    out: List[Optional[Decision]] = [None] * len(payload)
    if payload and _node_door():
        node = _node_post(
            "/decide/batch",
            {"items": [{**p, "route": "node"} for p in payload]},
            _node_timeout(timeout),
        )
        answers = (node or {}).get("answers") or []
        for i, a in enumerate(answers[: len(payload)]):
            if isinstance(a, dict) and "answer" in a and "status" not in a:
                out[i] = _shape(a)
    rest = [i for i, d in enumerate(out) if d is None]
    if not rest:
        return [d for d in out if d is not None]
    try:
        got = _post("/decide/batch", {"items": [payload[i] for i in rest]}, timeout).get(
            "answers", []
        )
        for i, a in zip(rest, got):
            out[i] = _shape(a)
    except DecideUnavailableError as down:
        if not _local_allowed():
            raise
        for i, d in zip(rest, _local_batch(fork, [items[i] for i in rest], down)):
            out[i] = d
    return [d for d in out if d is not None]


@dataclass
class MultiDecision:
    """One context, many typed answers. `answers[name]` is a Decision; teach each
    one through `outcome(answers[name].decision_id, reward)`."""

    answers: Dict[str, Decision]
    state_key: str
    fork: str
    from_evidence: int = 0
    from_model: int = 0
    llm_calls: int = 0
    unlearnable: List[str] = field(default_factory=list)
    latency_ms: float = 0.0
    raw: Dict[str, Any] = field(default_factory=dict)

    def __getitem__(self, name: str) -> Decision:
        return self.answers[name]


def decide_multi(
    fork: str,
    context: str,
    questions: Sequence[Dict[str, Any]],
    *,
    min_confidence: float = 0.0,
    timeout: float = 90.0,
) -> MultiDecision:
    """Ask several typed questions of ONE messy context in one call.

        r = decide_multi("risk", blob, [
            {"name": "fraud", "kind": "yesno"},
            {"name": "churn", "kind": "score", "options": ["low", "mid", "high"]},
            {"name": "escalation", "kind": "choice", "options": ["none", "tier1", "tier2"]},
        ])
        r["fraud"].answer, r["fraud"].source     # engine = learned, llm = a model was asked
        outcome(r["escalation"].decision_id, +1)  # teach that one question

    The door keys every question on ONE stable descriptor of the context (its
    shape plus a hash of the normalised text -- timestamps and ids do not count),
    so a taught question answers from evidence while the cold ones share a
    single brain prompt (`llm_calls` is 0 or 1, never N). A `score` question
    with no options is answered but cannot be learned; it is listed in
    `unlearnable` -- give it options to make it a scale the door can learn."""
    qs = []
    for q in questions:
        item = {
            "name": str(q.get("name", "")).strip(),
            "kind": q.get("kind", "choice"),
            "question": q.get("question", ""),
            "min_confidence": q.get("min_confidence", min_confidence),
        }
        if q.get("options") is not None:
            item["options"] = [str(o) for o in q["options"]]
        qs.append(item)
    body = {"context": context, "fork": _domain(fork), "questions": qs}
    if _local_only():
        raise DecideUnavailableError(_MULTI_IS_DOOR_ONLY)
    try:
        d = _post("/decide/multi", body, timeout)
    except DecideUnavailableError as down:
        raise DecideUnavailableError(f"{down}; {_MULTI_IS_DOOR_ONLY}") from None
    return MultiDecision(
        answers={str(k): _shape(v) for k, v in (d.get("answers") or {}).items()},
        state_key=str(d.get("state_key", "")),
        fork=str(d.get("fork", fork)),
        from_evidence=int(d.get("from_evidence", 0) or 0),
        from_model=int(d.get("from_model", 0) or 0),
        llm_calls=int(d.get("llm_calls", 0) or 0),
        unlearnable=list(d.get("unlearnable") or []),
        latency_ms=float(d.get("latency_ms", 0.0) or 0.0),
        raw=d,
    )


def outcome(decision_id: str, reward: float, *, timeout: float = 15.0) -> Dict[str, Any]:
    """Teach the door: reward in -1..1 for the decision you acted on. An id the
    local backend issued goes back to it, wherever the door is."""
    did = str(decision_id)
    if _local_only() or did in _LOCAL_IDS:
        return _local_outcome(did, reward)
    if did.startswith("node-"):
        # only the node that issued it knows its (domain, state, answer); it relays a teach
        node = _node_post("/decide/outcome", {"decision_id": did, "reward": float(reward)},
                          _node_timeout(timeout))
        if node is not None:
            return node
    try:
        return _post("/decide/outcome", {"decision_id": did, "reward": float(reward)}, timeout)
    except DecideUnavailableError as down:
        if not _local_allowed():
            raise
        return _local_outcome(did, reward, down)


def teach(
    fork: str, state: str, answer: Any, reward: float, *, timeout: float = 15.0
) -> Dict[str, Any]:
    """Teach without a prior decision: 'in this state, this answer earned this'."""
    body = {"domain": _domain(fork), "state": state, "answer": answer, "reward": float(reward)}
    if _local_only():
        return _local_teach(fork, state, answer, reward)
    try:
        return _post("/decide/outcome", body, timeout)
    except DecideUnavailableError as down:
        if not _local_allowed():
            raise
        return _local_teach(fork, state, answer, reward, down)


def judge(
    output: str,
    criteria: Sequence[str],
    *,
    fork: str = "judge",
    min_confidence: float = 0.0,
    timeout: float = 120.0,
) -> Dict[str, Any]:
    """Grade unstructured output against criteria -- the eval-judge shape.

        r = judge(run_log, ["the tests passed", "no traceback"], fork="ci")
        for v in r["verdicts"]:
            v["pass"]        # True / False / None when it could not judge
            v["source"]      # engine = learned, llm = a model was asked
            v["probability"] # calibrated from outcomes, not a stated number

    `pass` is None, never False, when the door has no evidence and no model: a
    judge that cannot judge must not report a verdict. Correct one with
    `judge_outcome` and the next output of that SHAPE is answered from evidence
    with no model call.
    """
    crits = [str(c) for c in criteria if str(c).strip()]
    if not crits:
        raise ValueError("criteria must not be empty")
    return _post(
        "/judge",
        {
            "output": str(output),
            "criteria": crits[:32],
            "domain": _domain(fork),
            "min_confidence": float(min_confidence),
        },
        timeout,
    )


def judge_outcome(
    decision_id: Optional[str] = None,
    verdict_was_right: Optional[bool] = None,
    *,
    output: Optional[str] = None,
    criterion: Optional[str] = None,
    should_pass: Optional[bool] = None,
    fork: str = "judge",
    timeout: float = 30.0,
) -> Dict[str, Any]:
    """Teach the judge: a verdict was right/wrong, or the truth outright."""
    if decision_id and verdict_was_right is not None:
        body: Dict[str, Any] = {
            "decision_id": str(decision_id),
            "verdict_was_right": bool(verdict_was_right),
        }
    elif criterion and should_pass is not None:
        body = {
            "output": str(output or ""),
            "criterion": str(criterion),
            "should_pass": bool(should_pass),
            "domain": _domain(fork),
        }
    else:
        raise ValueError(
            "pass decision_id + verdict_was_right, or criterion + should_pass (+ output)"
        )
    return _post("/judge/outcome", body, timeout)


def stats(timeout: float = 15.0) -> Dict[str, Any]:
    url = _url()
    req = urllib.request.Request(url + "/decide/stats")
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=_ctx(url)) as r:
            return json.loads(r.read().decode("utf-8") or "{}")
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise DecideUnavailableError(f"decide door unreachable at {url}: {e}") from None


__all__ = [
    "Decision",
    "MultiDecision",
    "DecideUnavailableError",
    "decide",
    "decide_batch",
    "decide_multi",
    "outcome",
    "teach",
    "judge",
    "judge_outcome",
    "stats",
]
