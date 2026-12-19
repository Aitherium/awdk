"""Copilot Fusion Local-First & Fairy Escalation Gate (``adk.fusion_gate``).

Enforces one platform-wide rule across ``FusionCenter`` (``adk.fusion``),
``AitherFusion``, ``aither-local-bridge``
(``:8287``), and ``awsh`` (``:8362``):

  1. Local $0 agents and local GPU models (``awdk``, ``aither``, ``aitherzeal-35b``,
     ``qwen4-35b-q4-dgx``, ``bonsai2.5-27b-5090``) handle work FIRST.
  2. Before invoking ANY non-local cloud model (DeepSeek, OpenRouter, Gemini,
     Claude, OpenAI) or escalating to an interactive external harness
     (``antigravity``, ``claude``, ``gemini``, ``codex``), ping the owner via a
     **Fairy Decision Card** (``awdesk`` / ``:8362/decisions``) with measured
     facts, estimated cost, and one-click options.
  3. Fail closed to **Stay Local ($0)**: if the owner ignores the Fairy nudge,
     the deadline expires, or the Fairy channel is unreachable, execution stays
     on local hardware instead of silently burning cloud or Antigravity tokens.
  4. When the owner clicks **Escalate to Antigravity**, hand off the task with
     the local agents' recon (notes, spec, verifier failures) into an approved
     Antigravity session so Antigravity starts hot instead of re-exploring.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import threading
import time
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

logger = logging.getLogger("adk.fusion_gate")

#: External / non-local harnesses that consume paid cloud or IDE credits and
#: must NEVER be auto-selected for background wakes or invoked without explicit
#: owner approval (directly or via a Fairy Decision Card).
NON_LOCAL_HARNESSES: frozenset[str] = frozenset({
    "antigravity",
    "claude",
    "claude-tty",
    "gemini",
    "codex",
    "opencode",
})

#: Preferred local $0 harness order when a caller omits ``harness`` or passes ``auto``.
LOCAL_HARNESS_PRIORITY: Tuple[str, ...] = (
    "awdk",
    "aither",
    "harness2",
    "openclaw",
    "hades",
    "hermes",
)

#: Decision keys accepted as approval on a Fairy escalation card.
APPROVAL_KEYS: frozenset[str] = frozenset({
    "approve_once",
    "approve_model",
    "approve_task",
    "approve_antigravity",
    "escalate_antigravity",
})

_LOCAL_HOST_HINTS: Tuple[str, ...] = (
    "127.0.0.1",
    "localhost",
    "0.0.0.0",
    "::1",
    "10.89.",
    "100.64.",
    "aitheros-",
    "aither-",
    "host.docker.internal",
    "host.containers.internal",
)

_LOCAL_MODEL_HINTS: Tuple[str, ...] = (
    "aitherzeal",
    "qwen4-35b-q4",
    "bonsai",
    "-5090",
    "-dgx",
    "-pool",
    "awzeal",
    "gemma4",
    "aither-orchestrator",
    "aither-best",
    "aither-fast",
    "aither-tiny",
    "aither-vision",
    "aither-local",
    "local",
)

_CLOUD_MODEL_HINTS: Tuple[str, ...] = (
    "google/",
    "anthropic/",
    "openai/",
    "gemini-",
    "claude-",
    "gpt-",
    "o1-",
    "o3-",
    "o4-",
    "deepseek-flash",
    "deepseek-chat",
    "deepseek-reasoner",
    "deepseek-v4",
    "deepseek-api",
    "antigravity",
)


def is_local_url(url: str) -> bool:
    """Return True when ``url`` points to loopback, container bridge, or AitherMesh."""
    low = (url or "").strip().lower()
    if not low:
        return False
    return any(h in low for h in _LOCAL_HOST_HINTS)


def is_non_local_harness(harness_id: str) -> bool:
    """Return True when ``harness_id`` invokes a non-local / cloud / IDE credit harness."""
    return (harness_id or "").strip().lower() in NON_LOCAL_HARNESSES


def is_local_model(model: str, base_url: str = "") -> bool:
    """Classify whether ``(model, base_url)`` executes locally at $0."""
    low_m = (model or "").strip().lower()
    if low_m == "antigravity" or low_m.startswith("antigravity:"):
        return False
    if base_url:
        if not is_local_url(base_url):
            return False
        # Loopback MicroScheduler/bridge can proxy explicit cloud models; treat
        # known local fleet names as local and explicit cloud prefixes on non-bridge
        # URLs conservatively.
        if any(h in low_m for h in _LOCAL_MODEL_HINTS):
            return True
        if any(h in low_m for h in _CLOUD_MODEL_HINTS):
            return False
        return True
    if any(h in low_m for h in _LOCAL_MODEL_HINTS):
        return True
    if any(h in low_m for h in _CLOUD_MODEL_HINTS):
        return False
    return False


def fairy_gate_env_enabled(default: bool = True) -> bool:
    """Read ``AITHER_FUSION_FAIRY_GATE`` (defaults to ``default``)."""
    raw = (os.environ.get("AITHER_FUSION_FAIRY_GATE") or "").strip().lower()
    if not raw:
        return default
    if raw in ("0", "false", "no", "off", "disabled"):
        return False
    if raw in ("1", "true", "yes", "on", "enabled"):
        return True
    return default


def resolve_awsh_url(explicit: str = "") -> str:
    """Resolve the reachable ``awsh`` harness daemon URL (host or container)."""
    for cand in (
        explicit,
        os.environ.get("AITHER_HARNESS_URL", ""),
        os.environ.get("AWSH_URL", ""),
        os.environ.get("AWRISE_SESSION_URL", ""),
    ):
        s = (cand or "").strip().rstrip("/")
        if s:
            return s
    if os.path.exists("/run/.containerenv") or os.path.exists("/.dockerenv"):
        return os.environ.get("AITHER_CONTAINER_HARNESS_URL", "http://10.89.2.1:8362").strip().rstrip("/")
    return "http://127.0.0.1:8362"


def resolve_awsh_token(explicit: str = "") -> str:
    """Resolve the ``awsh`` bearer token from env or standard 0600 token files."""
    if (explicit or "").strip():
        return explicit.strip()
    env_tok = (os.environ.get("AITHER_HARNESS_TOKEN") or "").strip()
    if env_tok:
        return env_tok
    candidates: List[Path] = []
    env_file = (os.environ.get("AITHER_HARNESS_TOKEN_FILE") or "").strip()
    if env_file:
        candidates.append(Path(env_file))
    candidates.extend([
        Path.home() / ".aither" / "harness_token",
        Path("/root/.aither/harness_token"),
        Path("/run/secrets/harness_token"),
        Path("/etc/aither/harness_token"),
    ])
    for path in candidates:
        try:
            if path.is_file():
                val = path.read_text(encoding="utf-8").strip()
                if val:
                    return val
        except OSError:
            continue
    return ""


@dataclass
class EscalationDecision:
    """Outcome of a Copilot Fusion Fairy escalation check."""

    decision: str  # stay_local | approve_once | approve_task | escalate_antigravity | pending_fairy | denied | timeout
    approved: bool
    target: str
    lane: str = ""
    card_id: str = ""
    reason: str = ""
    handoff_session_id: str = ""
    status: str = "resolved"  # resolved | pending_fairy | error
    waited_seconds: float = 0.0
    fallback_local: bool = False
    facts: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


class FairyApprovalCache:
    """Thread-safe TTL cache for owner-approved Fusion escalations."""

    def __init__(self, default_ttl_s: float = 900.0) -> None:
        self._ttl_s = max(30.0, float(default_ttl_s))
        self._lock = threading.Lock()
        self._grants: Dict[str, Tuple[float, str, str]] = {}  # key -> (expires_at, card_id, decision)

    def _prune(self, now: float) -> None:
        expired = [k for k, (exp, _, _) in self._grants.items() if exp <= now]
        for k in expired:
            self._grants.pop(k, None)

    def grant(
        self,
        scope_key: str,
        target: str,
        *,
        card_id: str = "",
        decision: str = "approve_once",
        ttl_s: Optional[float] = None,
    ) -> None:
        now = time.monotonic()
        exp = now + (self._ttl_s if ttl_s is None else max(10.0, float(ttl_s)))
        with self._lock:
            self._prune(now)
            self._grants[f"{scope_key}:{target.lower()}"] = (exp, card_id, decision)
            if decision == "approve_task":
                self._grants[f"{scope_key}:*"] = (exp, card_id, decision)

    def check(self, scope_key: str, target: str) -> Optional[Tuple[str, str]]:
        """Return ``(card_id, decision)`` if an active grant covers ``(scope_key, target)``."""
        now = time.monotonic()
        with self._lock:
            self._prune(now)
            for k in (f"{scope_key}:{target.lower()}", f"{scope_key}:*"):
                hit = self._grants.get(k)
                if hit and hit[0] > now:
                    return hit[1], hit[2]
        return None

    def clear(self) -> None:
        with self._lock:
            self._grants.clear()


_GLOBAL_CACHE = FairyApprovalCache()


def get_approval_cache() -> FairyApprovalCache:
    return _GLOBAL_CACHE


def _http_json(
    url: str,
    *,
    method: str = "GET",
    payload: Optional[Dict[str, Any]] = None,
    token: str = "",
    timeout_s: float = 10.0,
) -> Tuple[int, Dict[str, Any], str]:
    headers: Dict[str, str] = {"Accept": "application/json", "User-Agent": "aither-fusion-gate"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data: Optional[bytes] = None
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            doc = json.loads(raw) if raw.strip() else {}
            return int(resp.status or 200), (doc if isinstance(doc, dict) else {"data": doc}), ""
    except urllib.error.HTTPError as exc:
        raw = ""
        try:
            raw = exc.read().decode("utf-8", errors="replace")
        except Exception:  # noqa: BLE001
            pass
        try:
            doc = json.loads(raw) if raw.strip() else {}
        except ValueError:
            doc = {"detail": raw[:300]}
        return int(exc.code or 500), (doc if isinstance(doc, dict) else {"detail": raw[:300]}), raw[:300]
    except Exception as exc:  # noqa: BLE001
        return 0, {}, f"{type(exc).__name__}: {exc}"


def build_escalation_card_payload(
    *,
    target: str,
    lane: str = "fusion",
    reason: str = "",
    task_summary: str = "",
    local_model: str = "aitherzeal-35b",
    estimated_cost_usd: float = 0.0,
    workspace_dir: str = "",
    allow_antigravity: bool = True,
    allow_task_grant: bool = True,
    agent: str = "copilot-fusion",
    session_id: str = "",
    dedupe_key: str = "",
) -> Dict[str, Any]:
    """Build a 5-field Fairy Decision Card payload for ``POST /decisions``."""
    clean_target = (target or "non-local-model").strip()
    is_ag = clean_target.lower() == "antigravity"
    target_label = "Antigravity" if is_ag else clean_target

    title = f"Copilot Fusion: Escalate {lane} to {target_label}?"
    cost_str = (
        "Antigravity IDE quota"
        if is_ag
        else (f"~${estimated_cost_usd:.2f} est." if estimated_cost_usd > 0 else "non-local API credits")
    )
    summary = (
        f"{reason.strip()} " if reason.strip() else ""
    ) + f"Approve {target_label} ({cost_str}), or stay on local {local_model} ($0)."

    facts: List[str] = [
        f"Local baseline: {local_model} ($0)",
        f"Requested escalation: {target_label} ({cost_str})",
        f"Lane: {lane}",
    ]
    if workspace_dir:
        facts.append(f"Workspace: {workspace_dir[:140]}")
    if task_summary:
        facts.append(f"Task: {' '.join(task_summary.split())[:220]}")

    options: List[Dict[str, str]] = [
        {
            "key": "stay_local",
            "label": "Stay Local ($0)",
            "consequence": f"Keep running on local {local_model} with zero cloud or Antigravity token burn",
        },
        {
            "key": "approve_antigravity" if is_ag else "approve_once",
            "label": "Escalate to Antigravity" if is_ag else f"Approve {target_label}",
            "consequence": (
                "Open an interactive Antigravity session with full local agent context"
                if is_ag
                else f"Invoke {target_label} for this step ({cost_str})"
            ),
        },
    ]
    if allow_antigravity and not is_ag:
        options.append({
            "key": "escalate_antigravity",
            "label": "Escalate to Antigravity",
            "consequence": "Hand off this task (with local notes/spec/failures) to Google Antigravity",
        })
    if allow_task_grant and not is_ag:
        options.append({
            "key": "approve_task",
            "label": "Approve Task Cloud",
            "consequence": "Allow configured Fusion cloud tiers for the remainder of this task",
        })

    if not dedupe_key:
        h = hashlib.sha256(
            f"{lane}|{clean_target}|{workspace_dir}|{task_summary[:120]}".encode("utf-8")
        ).hexdigest()[:12]
        dedupe_key = f"fusion-escalate:{lane}:{clean_target.lower()}:{h}"

    return {
        "title": title[:140],
        "kind": "decision",
        "urgency": "high",
        "summary": summary[:400],
        "facts": facts,
        "options": options,
        "default": "stay_local",
        "dedupe_key": dedupe_key,
        "subject": "copilot-fusion",
        "agent": agent or "copilot-fusion",
        "raised_by": agent or "copilot-fusion",
        "session_id": session_id,
        "cwd": workspace_dir,
        "via": "copilot-fusion",
    }


def raise_fairy_escalation_card(
    *,
    target: str,
    lane: str = "fusion",
    reason: str = "",
    task_summary: str = "",
    local_model: str = "aitherzeal-35b",
    estimated_cost_usd: float = 0.0,
    workspace_dir: str = "",
    allow_antigravity: bool = True,
    allow_task_grant: bool = True,
    agent: str = "copilot-fusion",
    session_id: str = "",
    dedupe_key: str = "",
    awsh_url: str = "",
    token: str = "",
    local_only: bool = False,
) -> Tuple[str, Dict[str, Any], str]:
    """Raise a Fairy Decision Card via ``awsh`` ``POST /decisions`` (with local store fallback).

    Callers running inside ``adk.harnesses.daemon`` itself MUST pass
    ``local_only=True`` so raising a card never HTTP-hairpins back to ``:8362``.
    """
    payload = build_escalation_card_payload(
        target=target,
        lane=lane,
        reason=reason,
        task_summary=task_summary,
        local_model=local_model,
        estimated_cost_usd=estimated_cost_usd,
        workspace_dir=workspace_dir,
        allow_antigravity=allow_antigravity,
        allow_task_grant=allow_task_grant,
        agent=agent,
        session_id=session_id,
        dedupe_key=dedupe_key,
    )
    if not local_only:
        base = resolve_awsh_url(awsh_url)
        tok = resolve_awsh_token(token)
        if base and tok:
            code, doc, err = _http_json(
                f"{base}/decisions",
                method="POST",
                payload=payload,
                token=tok,
                timeout_s=20.0,
            )
            if 200 <= code < 300:
                cid = str(doc.get("id") or (doc.get("card") or {}).get("id") or "")
                if cid:
                    return cid, doc, ""
            logger.debug("POST %s/decisions returned %s (%s); trying local decision store", base, code, err)

    # Direct in-process store write (zero HTTP hairpin; notifies Fairy/relay asynchronously)
    try:
        from adk.decisions.store import DecisionCard, DecisionOption, DecisionSource, get_store

        card_kwargs: Dict[str, Any] = dict(
            id="",
            title=payload["title"],
            summary=payload["summary"],
            kind="decision",
            urgency="high",
            options=[
                DecisionOption(
                    key=o["key"],
                    label=o["label"],
                    consequence=o.get("consequence", ""),
                    recommended=(o["key"] == "stay_local"),
                )
                for o in payload["options"]
            ],
            default_key="stay_local",
            facts=payload["facts"],
            source=DecisionSource(
                session_id=session_id,
                agent=payload["agent"],
                cwd=workspace_dir,
                pid=0,
                session_pid=0,
            ),
        )
        dc_fields = set(getattr(DecisionCard, "__dataclass_fields__", {}) or {})
        if "dedupe_key" in dc_fields and payload.get("dedupe_key"):
            card_kwargs["dedupe_key"] = payload["dedupe_key"]
        if "subject" in dc_fields and payload.get("subject"):
            card_kwargs["subject"] = payload["subject"]
        card = DecisionCard(**card_kwargs)
        created = get_store().create(card)
        if created is card:
            def _bg_deliver(c: Any) -> None:
                try:
                    from adk.decisions.delivery import deliver_on_raise

                    deliver_on_raise(c)
                except Exception:  # noqa: BLE001
                    pass

            threading.Thread(target=_bg_deliver, args=(created,), daemon=True).start()
        return created.id, created.to_dict(), ""
    except Exception as exc:  # noqa: BLE001
        return "", {}, f"fairy_channel_unavailable: {type(exc).__name__}: {exc}"


def _extract_answer_key(card_doc: Dict[str, Any]) -> Tuple[str, str]:
    """Return ``(status, answer_key)`` from a decision card dict."""
    card = card_doc.get("card") if isinstance(card_doc.get("card"), dict) else card_doc
    if not isinstance(card, dict):
        return "unknown", ""
    status = str(card.get("status") or "open").strip().lower()
    ans = card.get("answer")
    if isinstance(ans, dict):
        key = str(ans.get("key") or ans.get("option") or ans.get("choice") or "").strip().lower()
    elif isinstance(ans, str):
        key = ans.strip().lower()
    else:
        key = str(card.get("answer_key") or "").strip().lower()
    return status, key


def check_fairy_card(
    card_id: str,
    *,
    awsh_url: str = "",
    token: str = "",
    local_only: bool = False,
) -> Tuple[str, str, Dict[str, Any]]:
    """Read current ``(status, answer_key, raw_doc)`` for a Fairy Decision Card."""
    if not card_id:
        return "missing", "", {}
    if not local_only:
        base = resolve_awsh_url(awsh_url)
        tok = resolve_awsh_token(token)
        if base and tok:
            code, doc, _err = _http_json(
                f"{base}/decisions/{card_id}",
                method="GET",
                token=tok,
                timeout_s=5.0,
            )
            if 200 <= code < 300:
                st, key = _extract_answer_key(doc)
                return st, key, doc
    try:
        from adk.decisions.store import get_store

        card = get_store().get(card_id)
        if card is not None:
            doc = card.to_dict()
            st, key = _extract_answer_key(doc)
            return st, key, doc
    except Exception:  # noqa: BLE001
        pass
    return "unknown", "", {}


def decision_from_card_answer(
    *,
    status: str,
    answer_key: str,
    target: str,
    lane: str,
    card_id: str,
    waited_s: float = 0.0,
) -> EscalationDecision:
    """Convert a Fairy card status + answer key into a typed ``EscalationDecision``."""
    st = (status or "").strip().lower()
    key = (answer_key or "").strip().lower()

    if st == "open":
        return EscalationDecision(
            decision="pending_fairy",
            approved=False,
            target=target,
            lane=lane,
            card_id=card_id,
            reason="Waiting for owner response on Fairy decision card",
            status="pending_fairy",
            waited_seconds=round(waited_s, 2),
            fallback_local=False,
        )

    if st == "answered" and key in ("escalate_antigravity", "approve_antigravity"):
        return EscalationDecision(
            decision="escalate_antigravity",
            approved=True,
            target="antigravity",
            lane=lane,
            card_id=card_id,
            reason="Owner approved escalation to Antigravity via Fairy card",
            status="resolved",
            waited_seconds=round(waited_s, 2),
        )

    if st == "answered" and key in ("approve_once", "approve_model", "approve_task"):
        return EscalationDecision(
            decision="approve_task" if key == "approve_task" else "approve_once",
            approved=True,
            target=target,
            lane=lane,
            card_id=card_id,
            reason=f"Owner approved {target} ({key}) via Fairy card",
            status="resolved",
            waited_seconds=round(waited_s, 2),
        )

    if st in ("expired", "timeout"):
        return EscalationDecision(
            decision="timeout",
            approved=False,
            target=target,
            lane=lane,
            card_id=card_id,
            reason="Fairy approval timed out; staying local ($0)",
            status="resolved",
            waited_seconds=round(waited_s, 2),
            fallback_local=True,
        )

    return EscalationDecision(
        decision="stay_local",
        approved=False,
        target=target,
        lane=lane,
        card_id=card_id,
        reason=f"Owner kept execution local ({st}:{key or 'stay_local'})",
        status="resolved",
        waited_seconds=round(waited_s, 2),
        fallback_local=True,
    )


def request_fairy_escalation(
    *,
    target: str,
    lane: str = "fusion",
    reason: str = "",
    task_summary: str = "",
    local_model: str = "aitherzeal-35b",
    estimated_cost_usd: float = 0.0,
    workspace_dir: str = "",
    scope_key: str = "",
    wait: bool = True,
    timeout_s: float = 120.0,
    allow_antigravity: bool = True,
    allow_task_grant: bool = True,
    agent: str = "copilot-fusion",
    session_id: str = "",
    awsh_url: str = "",
    token: str = "",
    cache: Optional[FairyApprovalCache] = None,
) -> EscalationDecision:
    """Synchronous Fairy escalation gate. Always fails closed to ``stay_local``."""
    eff_cache = cache or _GLOBAL_CACHE
    eff_scope = scope_key or f"{workspace_dir or 'default'}:{lane}"
    cached = eff_cache.check(eff_scope, target)
    if cached is not None:
        cid, dec = cached
        return EscalationDecision(
            decision=dec,
            approved=True,
            target=target,
            lane=lane,
            card_id=cid,
            reason=f"Using active Fairy approval ({cid})",
            status="resolved",
        )

    card_id, _doc, err = raise_fairy_escalation_card(
        target=target,
        lane=lane,
        reason=reason,
        task_summary=task_summary,
        local_model=local_model,
        estimated_cost_usd=estimated_cost_usd,
        workspace_dir=workspace_dir,
        allow_antigravity=allow_antigravity,
        allow_task_grant=allow_task_grant,
        agent=agent,
        session_id=session_id,
        awsh_url=awsh_url,
        token=token,
    )
    if not card_id:
        return EscalationDecision(
            decision="stay_local",
            approved=False,
            target=target,
            lane=lane,
            card_id="",
            reason=f"Fairy card could not be raised ({err}); failing closed to local ($0)",
            status="error",
            fallback_local=True,
        )

    if not wait or timeout_s <= 0:
        return EscalationDecision(
            decision="pending_fairy",
            approved=False,
            target=target,
            lane=lane,
            card_id=card_id,
            reason="Fairy escalation card raised; awaiting owner decision",
            status="pending_fairy",
            fallback_local=False,
        )

    t0 = time.monotonic()
    deadline = t0 + max(1.0, float(timeout_s))
    base = resolve_awsh_url(awsh_url)
    tok = resolve_awsh_token(token)

    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return decision_from_card_answer(
                status="timeout",
                answer_key="",
                target=target,
                lane=lane,
                card_id=card_id,
                waited_s=time.monotonic() - t0,
            )
        # Prefer daemon's native /decisions/{id}/wait long-poll when available
        if base and tok:
            poll_t = max(1, min(int(remaining), 25))
            code, doc, _err = _http_json(
                f"{base}/decisions/{card_id}/wait?timeout={poll_t}",
                method="GET",
                token=tok,
                timeout_s=float(poll_t) + 5.0,
            )
            if 200 <= code < 300:
                st, key = _extract_answer_key(doc)
                if st != "open":
                    verdict = decision_from_card_answer(
                        status=st,
                        answer_key=key,
                        target=target,
                        lane=lane,
                        card_id=card_id,
                        waited_s=time.monotonic() - t0,
                    )
                    if verdict.approved:
                        eff_cache.grant(eff_scope, verdict.target, card_id=card_id, decision=verdict.decision)
                    return verdict
                continue
            if code == 408:
                continue
        # Fallback poll
        st, key, _raw = check_fairy_card(card_id, awsh_url=awsh_url, token=token)
        if st not in ("open", "unknown"):
            verdict = decision_from_card_answer(
                status=st,
                answer_key=key,
                target=target,
                lane=lane,
                card_id=card_id,
                waited_s=time.monotonic() - t0,
            )
            if verdict.approved:
                eff_cache.grant(eff_scope, verdict.target, card_id=card_id, decision=verdict.decision)
            return verdict
        time.sleep(min(1.0, max(0.1, deadline - time.monotonic())))


async def async_request_fairy_escalation(**kwargs: Any) -> EscalationDecision:
    """Non-blocking async wrapper around :func:`request_fairy_escalation`."""
    return await asyncio.to_thread(request_fairy_escalation, **kwargs)


def handoff_to_antigravity(
    *,
    task: str,
    workspace_dir: str = "",
    local_summary: str = "",
    spec: str = "",
    failures: str = "",
    card_id: str = "",
    reason: str = "",
    awsh_url: str = "",
    token: str = "",
) -> Tuple[bool, str, str]:
    """Spawn an owner-approved Antigravity session with full local agent context.

    Returns ``(ok, session_id, detail)``. Requires a Fairy approval card id or
    explicit owner approval; never invoked automatically without approval.
    """
    base = resolve_awsh_url(awsh_url)
    tok = resolve_awsh_token(token)
    if not base or not tok:
        return False, "", "awsh daemon URL or bearer token unavailable for Antigravity handoff"

    title_snip = " ".join((task or "Copilot Fusion escalation").split())[:72]
    create_body: Dict[str, Any] = {
        "harness": "antigravity",
        "cwd": workspace_dir or "",
        "title": f"Fusion Escalation: {title_snip}",
        "escalation_approved": True,
        "escalation_card_id": card_id,
        "escalation_reason": reason or "Owner approved escalation via Fairy decision card",
    }
    code, created, err = _http_json(
        f"{base}/sessions",
        method="POST",
        payload=create_body,
        token=tok,
        timeout_s=20.0,
    )
    if not (200 <= code < 300):
        return False, "", f"POST /sessions failed ({code}): {created.get('detail') or err}"
    sid = str(created.get("id") or "")
    if not sid:
        return False, "", "awsh returned no session id for Antigravity handoff"

    blocks = [
        f"[Copilot Fusion Escalation — Fairy Card {card_id or 'owner-approved'}]",
        f"Workspace: {workspace_dir or '(unspecified)'}",
    ]
    if reason:
        blocks.append(f"Why escalated from local agents: {reason}")
    blocks.append(f"\n## Task\n{task.strip()}")
    if local_summary:
        blocks.append(f"\n## Local Agent Recon & Attempts\n{local_summary[:3000]}")
    if spec:
        blocks.append(f"\n## Architect Spec\n{spec[:2500]}")
    if failures:
        blocks.append(f"\n## Verifier / Ignis Failures\n{failures[:3000]}")
    handoff_prompt = "\n".join(blocks)

    icode, _idoc, ierr = _http_json(
        f"{base}/sessions/{sid}/input",
        method="POST",
        payload={"text": handoff_prompt},
        token=tok,
        timeout_s=20.0,
    )
    if not (200 <= icode < 300):
        return False, sid, f"session created ({sid}) but initial handoff input failed ({icode}): {ierr}"
    return True, sid, f"handed off to Antigravity session {sid}"


async def async_handoff_to_antigravity(**kwargs: Any) -> Tuple[bool, str, str]:
    """Async wrapper for :func:`handoff_to_antigravity`."""
    return await asyncio.to_thread(handoff_to_antigravity, **kwargs)


@dataclass
class HumanGuidanceDecision:
    """Result of a Tier-4 human-in-the-loop guidance escalation after automated tiers fail."""

    received: bool
    action: str  # provide_guidance | keep_checkpoint | timeout | unavailable
    guidance: str = ""
    card_id: str = ""
    decided_by: str = ""
    elapsed_s: float = 0.0
    reason: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def _extract_guidance_note(card_doc: Dict[str, Any]) -> str:
    """Extract free-text human guidance from a Decision Card answer document."""
    card = card_doc.get("card") if isinstance(card_doc.get("card"), dict) else card_doc
    if not isinstance(card, dict):
        return ""
    ans = card.get("answer")
    candidates: List[Any] = []
    if isinstance(ans, dict):
        for k in ("guidance", "note", "text", "comment", "message", "free_text", "rationale", "value"):
            if ans.get(k):
                candidates.append(ans.get(k))
    for k in ("guidance", "note", "resolution_note", "answer_note", "comment"):
        if card.get(k):
            candidates.append(card.get(k))
    for val in candidates:
        s = str(val).strip()
        if s:
            return s
    return ""


def build_human_guidance_card_payload(
    *,
    task_summary: str,
    failures_summary: str = "",
    spec_summary: str = "",
    workspace_dir: str = "",
    models_tried: Optional[List[str]] = None,
    round_index: int = 1,
    agent: str = "copilot-fusion",
    session_id: str = "",
    dedupe_key: str = "",
) -> Dict[str, Any]:
    """Build a Tier-4 Fairy Decision Card requesting human guidance before review."""
    tried = ", ".join(m for m in (models_tried or []) if m) or "local + Tier-2 + Tier-3 closer"
    title = f"Copilot Fusion: Human Guidance Needed (Round {round_index})"
    summary = (
        f"Automated Fusion tiers ({tried}) could not clear Ignis verification. "
        "Reply with guidance to re-dispatch the crew before review, or keep the current checkpoint."
    )
    facts: List[str] = [
        f"Models tried: {tried}",
        f"Guidance round: {round_index}",
    ]
    if workspace_dir:
        facts.append(f"Workspace: {workspace_dir[:140]}")
    if task_summary:
        facts.append(f"Task: {' '.join(task_summary.split())[:220]}")
    if spec_summary:
        facts.append(f"Spec excerpt: {' '.join(spec_summary.split())[:220]}")
    if failures_summary:
        facts.append(f"Latest Ignis failure: {' '.join(failures_summary.split())[:280]}")

    options: List[Dict[str, str]] = [
        {
            "key": "provide_guidance",
            "label": "Send Guidance Back to Crew",
            "consequence": "Attach your guidance note and re-dispatch Demiurge -> Ignis -> Closer before review",
        },
        {
            "key": "keep_checkpoint",
            "label": "Stop & Keep Best Checkpoint",
            "consequence": "Preserve the best MCTS checkpoint and stop without spending more tokens",
        },
    ]

    if not dedupe_key:
        h = hashlib.sha256(
            f"human-guidance|{round_index}|{workspace_dir}|{task_summary[:120]}".encode("utf-8")
        ).hexdigest()[:12]
        dedupe_key = f"fusion-human-guidance:{round_index}:{h}"

    return {
        "title": title[:140],
        "kind": "decision",
        "urgency": "high",
        "summary": summary[:400],
        "facts": facts,
        "options": options,
        "default": "keep_checkpoint",
        "allow_free_text": True,
        "dedupe_key": dedupe_key,
        "subject": "copilot-fusion-guidance",
        "agent": agent or "copilot-fusion",
        "raised_by": agent or "copilot-fusion",
        "session_id": session_id,
        "cwd": workspace_dir,
        "via": "copilot-fusion",
    }


def request_human_guidance(
    *,
    task_summary: str,
    failures_summary: str = "",
    spec_summary: str = "",
    workspace_dir: str = "",
    models_tried: Optional[List[str]] = None,
    round_index: int = 1,
    timeout_s: float = 600.0,
    poll_interval_s: float = 2.0,
    agent: str = "copilot-fusion",
    session_id: str = "",
    awsh_url: str = "",
    token: str = "",
    local_only: bool = False,
) -> HumanGuidanceDecision:
    """Raise a Tier-4 Human Guidance Decision Card and wait for owner guidance.

    Fails closed to ``keep_checkpoint`` on timeout or unreachable Fairy channel so
    automated jobs never hang indefinitely.
    """
    t0 = time.monotonic()
    payload = build_human_guidance_card_payload(
        task_summary=task_summary,
        failures_summary=failures_summary,
        spec_summary=spec_summary,
        workspace_dir=workspace_dir,
        models_tried=models_tried,
        round_index=round_index,
        agent=agent,
        session_id=session_id,
    )

    card_id = ""
    err_detail = ""
    if not local_only:
        base = resolve_awsh_url(awsh_url)
        tok = resolve_awsh_token(token)
        if base and tok:
            code, doc, err = _http_json(
                f"{base}/decisions",
                method="POST",
                payload=payload,
                token=tok,
                timeout_s=20.0,
            )
            if 200 <= code < 300:
                card_id = str(doc.get("id") or (doc.get("card") or {}).get("id") or "")
            else:
                err_detail = f"POST /decisions returned {code}: {err}"

    if not card_id:
        try:
            from adk.decisions.store import DecisionCard, DecisionOption, DecisionSource, get_store

            card_kwargs: Dict[str, Any] = dict(
                id="",
                title=payload["title"],
                summary=payload["summary"],
                kind="decision",
                urgency="high",
                options=[
                    DecisionOption(
                        key=o["key"],
                        label=o["label"],
                        consequence=o.get("consequence", ""),
                        recommended=(o["key"] == "provide_guidance"),
                    )
                    for o in payload["options"]
                ],
                default_key="keep_checkpoint",
                facts=payload["facts"],
                source=DecisionSource(
                    session_id=session_id,
                    agent=payload["agent"],
                    cwd=workspace_dir,
                    pid=0,
                    session_pid=0,
                ),
            )
            dc_fields = set(getattr(DecisionCard, "__dataclass_fields__", {}) or {})
            if "dedupe_key" in dc_fields and payload.get("dedupe_key"):
                card_kwargs["dedupe_key"] = payload["dedupe_key"]
            if "subject" in dc_fields and payload.get("subject"):
                card_kwargs["subject"] = payload["subject"]
            card = DecisionCard(**card_kwargs)
            created = get_store().create(card)
            card_id = str(created.id or "")
            if created is card:
                def _bg_deliver(c: Any) -> None:
                    try:
                        from adk.decisions.delivery import deliver_on_raise

                        deliver_on_raise(c)
                    except Exception:  # noqa: BLE001
                        pass

                threading.Thread(target=_bg_deliver, args=(created,), daemon=True).start()
        except Exception as exc:  # noqa: BLE001
            return HumanGuidanceDecision(
                received=False,
                action="unavailable",
                card_id="",
                elapsed_s=round(time.monotonic() - t0, 2),
                reason=err_detail or f"fairy_channel_unavailable: {type(exc).__name__}: {exc}",
            )

    if not card_id:
        return HumanGuidanceDecision(
            received=False,
            action="unavailable",
            elapsed_s=round(time.monotonic() - t0, 2),
            reason=err_detail or "no_card_id",
        )

    deadline = t0 + max(1.0, float(timeout_s))
    sleep_s = max(0.25, min(float(poll_interval_s), 5.0))
    while time.monotonic() < deadline:
        st, key, doc = check_fairy_card(
            card_id,
            awsh_url=awsh_url,
            token=token,
            local_only=local_only,
        )
        if st in ("answered", "resolved", "closed", "decided") or key:
            note = _extract_guidance_note(doc)
            decided_by = str(
                ((doc.get("card") or doc).get("answer") or {}).get("by", "")
                if isinstance((doc.get("card") or doc).get("answer"), dict)
                else ""
            )
            if key == "provide_guidance" or (note and key != "keep_checkpoint"):
                return HumanGuidanceDecision(
                    received=True,
                    action="provide_guidance",
                    guidance=note or "Owner requested a retry pass with closer inspection of the Ignis failure.",
                    card_id=card_id,
                    decided_by=decided_by or "owner",
                    elapsed_s=round(time.monotonic() - t0, 2),
                    reason="human_guidance_received",
                )
            return HumanGuidanceDecision(
                received=False,
                action="keep_checkpoint",
                guidance=note,
                card_id=card_id,
                decided_by=decided_by or "owner",
                elapsed_s=round(time.monotonic() - t0, 2),
                reason=f"owner_selected_{key or st}",
            )
        if st in ("expired", "dismissed", "cancelled"):
            return HumanGuidanceDecision(
                received=False,
                action="timeout",
                card_id=card_id,
                elapsed_s=round(time.monotonic() - t0, 2),
                reason=f"card_{st}",
            )
        time.sleep(min(sleep_s, max(0.1, deadline - time.monotonic())))

    return HumanGuidanceDecision(
        received=False,
        action="timeout",
        card_id=card_id,
        elapsed_s=round(time.monotonic() - t0, 2),
        reason="human_guidance_timeout",
    )


async def async_request_human_guidance(**kwargs: Any) -> HumanGuidanceDecision:
    """Non-blocking async wrapper around :func:`request_human_guidance`."""
    return await asyncio.to_thread(request_human_guidance, **kwargs)
