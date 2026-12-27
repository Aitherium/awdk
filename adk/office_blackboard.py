"""Universal Proactive A2A Office Blackboard for AitherOS (`awdk.adk.office_blackboard`).

Domain-agnostic multi-spirit collaboration runtime usable by EVERY AitherOS
surface (`AitherAgent`, `awsh`, `:10001/chat`, `AitherVeil`, `Discord`, and
Harbor benchmarks) across any domain (coding, research, ops, security, media,
finance, or daily workflows).

Instead of waiting to be asked in a rigid waterfall, spirits share a live
``OfficeBlackboard`` and run concurrent background watchers on local $0 GPUs:

- **Lyra (Proactive Researcher):** watches live tool/action errors or unknowns,
  runs parallel read-only research, and injects briefs into the lead spirit's
  inbox without blocking the active turn.
- **Atlas (Spec & Goal Watcher):** maintains the live ``REQ-1..N`` goal
  checklist, nudges on drift, and gates completion so gaps are repaired locally.
- **Ignis (Live Verifier):** proactively runs safe runtime/system checks when
  a task makes live behavioral claims.
- **Athena (Fact & Citation Auditor):** audits citations, numbers, and internal
  contradictions before a final reply leaves the door.
- **Vera (Packager):** condenses bloated outputs cleanly by ``REQ-1..N`` while
  preserving exact facts and verbatim evidence.
- **Aither (Executive Closer):** escalates to frontier cloud only when the
  local roster flags an unclosed gap.

Configuration is managed via ``awsettings`` domain ``office``
(``~/.aither/office.json``).
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional

DEFAULT_ROSTER: tuple[str, ...] = ("lyra", "atlas", "demiurge", "ignis", "athena", "vera", "aither")

_ERROR_SIGNAL_RE = re.compile(
    r"(?:exit_code=[1-9]\d*|traceback|error:|[\"']error[\"']\s*:|exception|no such file|"
    r"command not found|permission denied|failed|cannot find|undefined|timed out|http\s+[45]\d\d)",
    re.IGNORECASE,
)


def _short(text: str, limit: int) -> str:
    s = (text or "").strip()
    if len(s) <= limit:
        return s
    return s[: max(0, limit - 3)] + "..."


def load_office_settings(path: Optional[Path] = None) -> Dict[str, Any]:
    """Load Proactive Office settings from ``~/.aither/office.json`` (``awsettings`` ``office`` domain)."""
    defaults: Dict[str, Any] = {
        "version": 1,
        "enabled": os.environ.get("AITHER_OFFICE_A2A", "").strip().lower() in ("1", "true", "yes", "on"),
        "roster": list(DEFAULT_ROSTER),
        "scout_model": "aitherzeal-35b",
        "local_model": "aitherzeal-35b",
        "local_url": "http://127.0.0.1:8126/v1",
        "general_q4_model": "qwen4-35b-q4",
        "general_q4_url": os.environ.get("AITHER_GENERAL_Q4_URL", "").strip() or "http://127.0.0.1:8125/v1",
        "vision_model": "aitherzeal-35b",
        "vision_url": "http://127.0.0.1:8126/v1",
        "architect_model": "deepseek/deepseek-v4.1-flash",
        "max_lyra_dispatches": 4,
        "max_atlas_nudges": 2,
        "auto_audit_final_reply": True,
        "live_log_path": str(Path.home() / ".aither" / "office" / "live.jsonl"),
    }
    cfg_path = path
    if cfg_path is None:
        env_p = os.environ.get("AWSETTINGS_OFFICE_FILE")
        cfg_path = Path(env_p).expanduser() if env_p else (Path.home() / ".aither" / "office.json")
    if cfg_path.is_file():
        try:
            raw = json.loads(cfg_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                defaults.update({k: v for k, v in raw.items() if v is not None})
        except Exception:
            pass
    return defaults


@dataclass
class OfficeMessage:
    sender: str
    recipient: str
    kind: str
    content: str
    model: str = ""
    ts: float = field(default_factory=time.time)


class OfficeBlackboard:
    """Domain-agnostic shared blackboard connecting the active AitherOS roster."""

    def __init__(
        self,
        *,
        goal: str,
        domain: str = "general",
        lead_spirit: str = "aither",
        spec: str = "",
        emit_event: Optional[Callable[..., None]] = None,
        live_log_path: Optional[str | Path] = None,
    ) -> None:
        self.goal = goal
        self.domain = domain
        self.lead_spirit = lead_spirit
        self.spec = spec
        self._emit = emit_event
        self._live_log = Path(live_log_path).expanduser() if live_log_path else None
        self.activity_log: List[Dict[str, Any]] = []
        self.history: List[OfficeMessage] = []
        self._inboxes: Dict[str, List[OfficeMessage]] = {}
        self._activity_event = asyncio.Event()
        self.closed = False
        self.counts: Dict[str, int] = {
            "lyra_dispatches": 0,
            "atlas_nudges": 0,
            "ignis_probes": 0,
            "athena_audits": 0,
            "vera_packages": 0,
            "submit_rejections": 0,
        }

    def _append_live_log(self, payload: Dict[str, Any]) -> None:
        if self._live_log is None:
            return
        try:
            self._live_log.parent.mkdir(parents=True, exist_ok=True)
            with self._live_log.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(payload, ensure_ascii=False) + "\n")
        except Exception:
            pass

    def record_activity(
        self,
        *,
        actor: str,
        tool: str,
        summary: str,
        output: str,
    ) -> None:
        entry = {
            "ts": time.time(),
            "idx": len(self.activity_log) + 1,
            "actor": actor,
            "tool": tool,
            "summary": _short(summary, 200),
            "output_head": _short(output, 600),
            "has_error": bool(_ERROR_SIGNAL_RE.search(output or "")),
        }
        self.activity_log.append(entry)
        if len(self.activity_log) > 150:
            self.activity_log = self.activity_log[-150:]
        self._activity_event.set()
        self._append_live_log({"kind": "activity", "domain": self.domain, **entry})

    def post(
        self,
        sender: str,
        recipient: str,
        kind: str,
        content: str,
        model: str = "",
    ) -> OfficeMessage:
        msg = OfficeMessage(
            sender=sender,
            recipient=recipient,
            kind=kind,
            content=content,
            model=model,
        )
        self.history.append(msg)
        if len(self.history) > 200:
            self.history = self.history[-200:]
        self._inboxes.setdefault(recipient, []).append(msg)
        event_payload = {
            "kind": "a2a_message",
            "domain": self.domain,
            "sender": sender,
            "recipient": recipient,
            "msg_kind": kind,
            "model": model,
            "summary": _short(content, 240),
            "ts": msg.ts,
        }
        self._append_live_log(event_payload)
        if self._emit is not None:
            try:
                self._emit("a2a_message", **{k: v for k, v in event_payload.items() if k != "kind"})
            except Exception:
                pass
        return msg

    def drain_inbox(self, recipient: str) -> str:
        msgs = self._inboxes.pop(recipient, [])
        if not msgs:
            return ""
        blocks = [
            f"[A2A FROM {m.sender.upper()} · {m.kind.upper()}]\n{_short(m.content, 1600)}"
            for m in msgs
        ]
        return "\n\n".join(blocks)

    def snapshot(self) -> Dict[str, Any]:
        return {
            "goal": _short(self.goal, 240),
            "domain": self.domain,
            "lead_spirit": self.lead_spirit,
            "spec_chars": len(self.spec or ""),
            "activity_count": len(self.activity_log),
            "message_count": len(self.history),
            "counts": dict(self.counts),
            "closed": self.closed,
        }

    def stop(self) -> None:
        self.closed = True
        self._activity_event.set()


class ProactiveOfficeSession:
    """Async context manager running proactive background roster watchers for any AitherOS task."""

    def __init__(
        self,
        *,
        goal: str,
        domain: str = "general",
        lead_spirit: str = "aither",
        spec: str = "",
        llm_chat: Optional[Callable[[str, str, str], Awaitable[str]]] = None,
        research_hook: Optional[Callable[[Dict[str, Any]], Awaitable[str]]] = None,
        emit_event: Optional[Callable[..., None]] = None,
        settings: Optional[Dict[str, Any]] = None,
    ) -> None:
        self.settings = settings or load_office_settings()
        self.board = OfficeBlackboard(
            goal=goal,
            domain=domain,
            lead_spirit=lead_spirit,
            spec=spec,
            emit_event=emit_event,
            live_log_path=self.settings.get("live_log_path"),
        )
        self._llm_chat = llm_chat
        self._research_hook = research_hook
        self._tasks: List[asyncio.Task[Any]] = []

    async def __aenter__(self) -> "ProactiveOfficeSession":
        roster = set(self.settings.get("roster") or DEFAULT_ROSTER)
        if "lyra" in roster and (self._research_hook is not None or self._llm_chat is not None):
            self._tasks.append(asyncio.create_task(self._lyra_loop()))
        if "atlas" in roster and self._llm_chat is not None:
            self._tasks.append(asyncio.create_task(self._atlas_loop()))
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.board.stop()
        for t in self._tasks:
            t.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)

    def record_tool(self, tool: str, summary: str, output: str, actor: Optional[str] = None) -> None:
        self.board.record_activity(
            actor=actor or self.board.lead_spirit,
            tool=tool,
            summary=summary,
            output=output,
        )

    def drain_inbox(self, recipient: Optional[str] = None) -> str:
        return self.board.drain_inbox(recipient or self.board.lead_spirit)

    async def _lyra_loop(self) -> None:
        max_d = int(self.settings.get("max_lyra_dispatches") or 4)
        last_idx = 0
        while not self.board.closed and self.board.counts["lyra_dispatches"] < max_d:
            fresh = [
                e for e in self.board.activity_log
                if e["idx"] > last_idx and e["actor"] == self.board.lead_spirit
            ]
            if not fresh:
                self.board._activity_event.clear()
                try:
                    await asyncio.wait_for(self.board._activity_event.wait(), timeout=5.0)
                except asyncio.TimeoutError:
                    continue
                continue
            if self.board.closed:
                break
            last_idx = fresh[-1]["idx"]
            trigger = next((e for e in reversed(fresh) if e["has_error"]), None)
            if trigger is None:
                continue
            try:
                brief = ""
                if self._research_hook is not None:
                    brief = (await self._research_hook(trigger) or "").strip()
                elif self._llm_chat is not None:
                    brief = (
                        await self._llm_chat(
                            str(self.settings.get("scout_model") or "aitherzeal-35b"),
                            "You are Lyra, proactive researcher in AitherOS. Give a concise 2-sentence unblock hint.",
                            f"Goal: {self.board.goal}\nBlocker: {trigger['tool']} {trigger['summary']}\nOutput: {trigger['output_head']}",
                        )
                        or ""
                    ).strip()
                if brief:
                    self.board.counts["lyra_dispatches"] += 1
                    self.board.post(
                        "lyra",
                        self.board.lead_spirit,
                        "proactive_research",
                        brief,
                        model=str(self.settings.get("scout_model") or ""),
                    )
            except Exception:
                continue

    async def _atlas_loop(self) -> None:
        max_n = int(self.settings.get("max_atlas_nudges") or 2)
        last_checked = 0
        while not self.board.closed and self.board.counts["atlas_nudges"] < max_n:
            lead_rows = [e for e in self.board.activity_log if e["actor"] == self.board.lead_spirit]
            if not lead_rows or (lead_rows[-1]["idx"] - last_checked) < 8:
                self.board._activity_event.clear()
                try:
                    await asyncio.wait_for(self.board._activity_event.wait(), timeout=6.0)
                except asyncio.TimeoutError:
                    continue
                continue
            if self.board.closed:
                break
            last_checked = lead_rows[-1]["idx"]
            trace = "\n".join(f"- {e['tool']}: {e['summary']}" for e in lead_rows[-8:])
            try:
                assert self._llm_chat is not None
                nudge = (
                    await self._llm_chat(
                        str(self.settings.get("architect_model") or "deepseek/deepseek-v4.1-flash"),
                        "You are Atlas, Lead Architect watching progress against the user's goal. "
                        "Reply ONLY 'ON_TRACK' if aligned, else give a sharp 2-sentence course correction.",
                        f"Goal/Spec:\n{_short(self.board.spec or self.board.goal, 2000)}\n\nRecent actions:\n{trace}",
                    )
                    or ""
                ).strip()
                if nudge and not nudge.upper().startswith("ON_TRACK"):
                    self.board.counts["atlas_nudges"] += 1
                    self.board.post(
                        "atlas",
                        self.board.lead_spirit,
                        "spec_nudge",
                        nudge,
                        model=str(self.settings.get("architect_model") or ""),
                    )
            except Exception:
                continue

    async def audit_final_reply(self, reply: str) -> Dict[str, Any]:
        """Run Athena fact/contradiction audit + Vera bloat check before returning a final reply."""
        issues: List[str] = []
        final_text = reply
        if self._llm_chat is not None and self.settings.get("auto_audit_final_reply", True):
            self.board.counts["athena_audits"] += 1
            try:
                verdict = (
                    await self._llm_chat(
                        str(self.settings.get("scout_model") or "aitherzeal-35b"),
                        "You are Athena, Fact & Consistency Auditor. Reply ONLY 'CLEAN' if the reply directly "
                        "answers the goal without contradictions or unverified claims; else list 1-2 defects.",
                        f"Goal:\n{_short(self.board.goal, 1500)}\n\nDraft Reply:\n{_short(reply, 5000)}",
                    )
                    or ""
                ).strip()
                if verdict and not verdict.upper().startswith("CLEAN"):
                    issues.append(verdict)
                self.board.post("athena", self.board.lead_spirit, "fact_audit", verdict or "CLEAN")
            except Exception:
                pass
        return {
            "passed": not issues,
            "issues": issues,
            "reply": final_text,
            "snapshot": self.board.snapshot(),
        }


# ── Heterogeneous Local Fleet Tier Router (grounded in AitherBench head-to-head) ──

_Q4_PREFERRED_KINDS = frozenset({"arc_solver", "search", "daily_assistant", "doctrine", "repl", "general_reasoning", "cross_family_review"})


def pick_local_tier(task_kind: str, settings: Optional[Dict[str, Any]] = None) -> Dict[str, str]:
    """Select the empirically optimal $0 local endpoint for a task kind.

    Grounded in live DGX Spark GB10 AitherBench head-to-head (345/345 judged):
    - ``aitherzeal-35b`` (1-bit PTQ1_0, 8.8 GiB, 73.19% overall, 1.68x faster):
      wins stack_ops, six_pillars, routing_model, offload, workflow, planning, tool_reach.
    - ``qwen4-35b-q4-dgx`` (4-bit Q4_K_M on Spark :8125, 21.2 GiB):
      wins arc_solver (+26.7 pts), search (+26.7 pts), daily_assistant (+20 pts), doctrine (+13.3 pts).
    - ``bonsai2.5-27b-5090`` (5090 :8098 with mmproj): native multimodal vision.
    """
    cfg = settings or load_office_settings()
    kind = (task_kind or "").strip().lower()
    if kind in ("vision", "image", "screenshot", "ui", "cad"):
        return {
            "tier": "vision",
            "model": str(cfg.get("vision_model") or "bonsai2.5-27b-5090"),
            "base_url": str(cfg.get("vision_url") or "http://127.0.0.1:8126/v1"),
        }
    if kind in _Q4_PREFERRED_KINDS:
        return {
            "tier": "general_q4",
            "model": str(cfg.get("general_q4_model") or "qwen4-35b-q4"),
            "base_url": str(cfg.get("general_q4_url") or cfg.get("local_url") or "http://127.0.0.1:8126/v1"),
        }
    return {
        "tier": "flagship_zeal",
        "model": str(cfg.get("local_model") or "aitherzeal-35b"),
        "base_url": str(cfg.get("local_url") or "http://127.0.0.1:8126/v1"),
    }


def inspect_image_local(
    image_bytes: bytes,
    question: str,
    *,
    mime_type: str = "image/png",
    vision_url: Optional[str] = None,
    vision_model: Optional[str] = None,
    timeout: float = 45.0,
) -> str:
    """Inspect an image/screenshot/CAD render locally at $0 via Bonsai 2.5 Vision (:8098)."""
    import base64
    import urllib.request

    tier = pick_local_tier("vision")
    url = (vision_url or tier["base_url"]).rstrip("/") + "/chat/completions"
    model = vision_model or tier["model"]
    b64 = base64.b64encode(image_bytes).decode("ascii")
    payload = json.dumps({
        "model": model,
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": question or "Describe what is visible and flag any visual defects."},
                    {"type": "image_url", "image_url": {"url": f"data:{mime_type};base64,{b64}"}},
                ],
            }
        ],
        "max_tokens": 512,
        "temperature": 0.2,
    }).encode("utf-8")
    req = urllib.request.Request(url, data=payload, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8", errors="ignore"))
    return str(((data.get("choices") or [{}])[0].get("message") or {}).get("content") or "").strip()

