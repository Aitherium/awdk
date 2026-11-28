"""Tests for the unified contextual voice session router and Antigravity mailbox parity."""

from __future__ import annotations

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from adk.harnesses.session_verbs import row_actions
from adk.harnesses.voice_router import (
    ActiveTargetStore,
    VoiceSessionRouter,
    parse_ordinal,
)


def _session(
    sid: str,
    *,
    title: str,
    harness: str = "claude",
    status: str = "idle",
    origin: str = "discovered",
    cwd: str = "/repo/aither",
    branch: str = "develop",
    last_activity_at: float = 1000.0,
    steer_capability: str = "turn-boundary",
) -> dict:
    row = {
        "id": sid,
        "title": title,
        "harness": harness,
        "harness_label": harness.title(),
        "status": status,
        "origin": origin,
        "cwd": cwd,
        "branch": branch,
        "last_activity_at": last_activity_at,
        "steer_capability": steer_capability,
    }
    row["actions"] = row_actions(row, local_windows=True)
    return row


class TestSessionVerbsAntigravity(unittest.TestCase):
    def test_antigravity_session_can_be_messaged_via_mailbox(self) -> None:
        row = {
            "id": "32d7e856-2d52-4089-85b7-0cf67d2b3ad5",
            "origin": "discovered",
            "harness": "antigravity",
            "status": "working",
            "steer_capability": "turn-boundary",
            "pid": 9999,
        }
        acts = row_actions(row, local_windows=True)
        self.assertTrue(acts["message"])
        self.assertNotIn("message", acts["why_not"])
        # Antigravity cannot be reopened with `claude --resume`, so focus stays honestly False.
        self.assertFalse(acts["focus"])
        self.assertIn("antigravity", acts["why_not"]["focus"])

    def test_gemini_still_refuses_mailbox(self) -> None:
        row = {
            "id": "gem-1",
            "origin": "daemon",
            "harness": "gemini",
            "status": "working",
            "steer_capability": "full",
        }
        acts = row_actions(row, local_windows=True)
        self.assertFalse(acts["message"])
        self.assertTrue(acts["input"])


class TestVoiceSessionRouter(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)
        self.clock = [1_700_000_000.0]
        self.store = ActiveTargetStore(
            self.tmp_path / "voice-target.json",
            now=lambda: self.clock[0],
        )
        self.sessions = [
            _session(
                "ag-11111111",
                title="Voice mode polish",
                harness="antigravity",
                status="working",
                cwd="/repo/AitherOS-Fresh",
                branch="develop",
                last_activity_at=200.0,
            ),
            _session(
                "cl-22222222",
                title="Billing API refactor",
                harness="claude",
                status="waiting-input",
                cwd="/repo/billing",
                branch="feat/stripe",
                last_activity_at=190.0,
            ),
            _session(
                "dm-33333333",
                title="Codex lint fix",
                harness="codex",
                status="working",
                origin="daemon",
                steer_capability="full",
                cwd="/repo/awdesk",
                branch="main",
                last_activity_at=180.0,
            ),
        ]
        self.decisions: list[dict] = []
        self.sent_inputs: list[tuple[str, str]] = []
        self.sent_messages: list[tuple[str, str, str]] = []
        self.focused: list[str] = []
        self.interrupted: list[str] = []
        self.spawned: list[dict] = []
        self.answered: list[tuple[str, str]] = []
        self.persona_status_snap: dict = {
            "summary": {"total_assigned": 2, "degraded_count": 0, "unassigned_count": 0},
            "assignments": {
                "aither": {
                    "persona_id": "aither",
                    "node_id": "rtx-5090",
                    "assigned": True,
                    "degraded": False,
                    "effective_voice_tier": "neural",
                    "voice_engine": "kokoro",
                },
                "lyra": {
                    "persona_id": "lyra",
                    "node_id": "spark-dgx",
                    "assigned": True,
                    "degraded": False,
                    "effective_voice_tier": "clone",
                    "voice_engine": "qwen3-tts",
                },
            },
            "unassigned": {},
        }
        self.rebalance_calls: int = 0

        def _fake_rebalance() -> dict:
            self.rebalance_calls += 1
            return {
                "ok": True,
                "plan": {
                    "migrations": [
                        {
                            "persona_id": "aither",
                            "from_node_id": "rtx-5090",
                            "to_node_id": "spark-dgx",
                            "reason": "source-gpu-sleep",
                        }
                    ],
                    "kept": ["lyra"],
                    "unassigned": {},
                    "assignments": {
                        "aither": {
                            "persona_id": "aither",
                            "node_id": "spark-dgx",
                            "assigned": True,
                        },
                        "lyra": {"persona_id": "lyra", "node_id": "spark-dgx", "assigned": True},
                    },
                },
            }

        self.router = VoiceSessionRouter(
            list_sessions=lambda: self.sessions,
            list_decisions=lambda: self.decisions,
            send_input=lambda sid, txt: self.sent_inputs.append((sid, txt)) or {"ok": True},
            send_message=lambda row, txt, auth, sender: (
                self.sent_messages.append((row["id"], txt, auth)) or {"ok": True}
            ),
            focus_session_fn=lambda row: (
                self.focused.append(row["id"]) or {"ok": True, "mode": "raised"}
            ),
            interrupt_session_fn=lambda sid: self.interrupted.append(sid) or {"ok": True},
            create_session_fn=lambda spec: (
                self.spawned.append(spec)
                or {"id": "new-44444444", "title": f"{spec['harness']} new"}
            ),
            answer_decision_fn=lambda cid, choice, note, via: (
                self.answered.append((cid, choice)) or {"ok": True}
            ),
            persona_status_fn=lambda: self.persona_status_snap,
            persona_rebalance_fn=_fake_rebalance,
            target_store=self.store,
            now=lambda: self.clock[0],
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_parse_ordinal_handles_pronoun_one(self) -> None:
        self.assertEqual(parse_ordinal("two"), 2)
        self.assertEqual(parse_ordinal("the second one"), 2)
        self.assertEqual(parse_ordinal("session 3"), 3)
        self.assertEqual(parse_ordinal("first"), 1)

    def test_instant_status_summary(self) -> None:
        res = self.router.route("what's running?")
        self.assertTrue(res["ok"])
        self.assertEqual(res["kind"], "status")
        self.assertIn("3 active sessions", res["spoken_reply"])
        self.assertIn("1 waiting on you", res["spoken_reply"])
        self.assertIn("Billing API refactor", res["spoken_reply"])

    def test_explicit_steer_to_antigravity_uses_mailbox_and_pins_target(self) -> None:
        res = self.router.route("tell antigravity to run the unit tests")
        self.assertTrue(res["ok"])
        self.assertEqual(res["kind"], "steered")
        self.assertEqual(res["action_result"]["channel"], "mailbox")
        self.assertEqual(self.sent_messages, [("ag-11111111", "run the unit tests", "owner")])
        self.assertEqual(self.store.get()["session_id"], "ag-11111111")

        # Follow-up without naming target routes contextually to the pinned Antigravity session!
        follow = self.router.route("and check the build afterwards")
        self.assertTrue(follow["ok"])
        self.assertEqual(follow["kind"], "steered")
        self.assertEqual(follow["target_session"]["id"], "ag-11111111")
        self.assertEqual(self.sent_messages[-1][1], "and check the build afterwards")

    def test_explicit_steer_to_daemon_pty_uses_immediate_input(self) -> None:
        res = self.router.route("tell codex to fix the warnings")
        self.assertTrue(res["ok"])
        self.assertEqual(res["kind"], "steered")
        self.assertEqual(res["action_result"]["channel"], "pty")
        self.assertTrue(res["action_result"]["landed_now"])
        self.assertEqual(self.sent_inputs, [("dm-33333333", "fix the warnings")])

    def test_single_waiting_session_gets_implicit_followup(self) -> None:
        # No pinned target, but exactly ONE session (cl-22222222) is waiting-input.
        res = self.router.route("go ahead and merge the migration")
        self.assertTrue(res["ok"])
        self.assertEqual(res["kind"], "steered")
        self.assertEqual(res["target_session"]["id"], "cl-22222222")

    def test_delegate_when_no_pinned_and_no_waiting_session(self) -> None:
        self.sessions[1]["status"] = "idle"
        res = self.router.route("what is the capital of Japan")
        self.assertTrue(res["ok"])
        self.assertEqual(res["kind"], "delegate")
        self.assertEqual(self.sent_messages, [])

    def test_fleet_verb_escapes_pinned_session_to_delegate(self) -> None:
        self.store.set("ag-11111111", title="Voice mode polish", harness="antigravity")
        res = self.router.route("gpu sleep")
        self.assertEqual(res["kind"], "delegate")
        self.assertEqual(self.sent_messages, [])

    def test_ambiguous_target_asks_clarification_then_executes_choice(self) -> None:
        self.sessions.append(
            _session(
                "cl-99999999",
                title="Billing invoice export",
                harness="claude",
                status="idle",
                cwd="/repo/billing",
            )
        )
        first = self.router.route("tell billing to re-run checks")
        self.assertTrue(first["ok"])
        self.assertEqual(first["kind"], "clarify")
        self.assertGreaterEqual(len(first["candidates"]), 2)

        second = self.router.route("the second one")
        self.assertTrue(second["ok"])
        self.assertEqual(second["kind"], "steered")
        self.assertEqual(second["target_session"]["id"], first["candidates"][1]["id"])
        self.assertEqual(self.sent_messages[-1][1], "re-run checks")

    def test_decision_card_answer_and_ambient_mic_gate(self) -> None:
        self.decisions = [
            {
                "id": "card-1",
                "title": "Deploy staging",
                "kind": "decision",
                "status": "open",
                "options": [
                    {"key": "approve", "label": "Approve", "recommended": True},
                    {"key": "deny", "label": "Deny"},
                ],
            }
        ]
        # Open-mic without speaker verification MUST fail closed.
        blocked = self.router.route("approve it", capture="open-mic", speaker_verified=False)
        self.assertFalse(blocked["ok"])
        self.assertEqual(blocked["kind"], "needs_confirmation")
        self.assertEqual(self.answered, [])

        # Push-to-talk answers cleanly.
        ok = self.router.route("approve it", capture="push-to-talk")
        self.assertTrue(ok["ok"])
        self.assertEqual(ok["kind"], "decision_answered")
        self.assertEqual(self.answered, [("card-1", "approve")])

    def test_scoped_awconnect_caller_cannot_steer_interrupt_or_spawn(self) -> None:
        # Allowed: status query
        st = self.router.route("what's running?", authority="scoped", surface="awconnect")
        self.assertTrue(st["ok"])
        self.assertEqual(st["kind"], "status")

        # Refused: steer, interrupt, spawn
        steer = self.router.route("tell codex to run rm", authority="scoped", surface="awconnect")
        self.assertFalse(steer["ok"])
        self.assertEqual(steer["kind"], "needs_owner")
        self.assertEqual(self.sent_inputs, [])

        intr = self.router.route("stop codex", authority="scoped", surface="awconnect")
        self.assertEqual(intr["kind"], "needs_owner")
        self.assertEqual(self.interrupted, [])

        sp = self.router.route(
            "start a new codex session to test", authority="scoped", surface="awconnect"
        )
        self.assertEqual(sp["kind"], "needs_owner")
        self.assertEqual(self.spawned, [])

    def test_spawn_and_interrupt_for_owner(self) -> None:
        sp = self.router.route("start a new codex session to fix lint errors")
        self.assertTrue(sp["ok"])
        self.assertEqual(sp["kind"], "spawned")
        self.assertEqual(self.spawned[0]["harness"], "codex")
        self.assertEqual(self.spawned[0]["prompt"], "fix lint errors")
        self.assertEqual(self.store.get()["session_id"], "new-44444444")

        intr = self.router.route("stop codex")
        self.assertTrue(intr["ok"])
        self.assertEqual(intr["kind"], "interrupted")
        self.assertEqual(self.interrupted, ["dm-33333333"])

    def test_focus_raises_claude_tab_and_pins_target(self) -> None:
        res = self.router.route("focus billing")
        self.assertTrue(res["ok"])
        self.assertEqual(res["kind"], "focused")
        self.assertEqual(self.focused, ["cl-22222222"])
        self.assertEqual(self.store.get()["session_id"], "cl-22222222")

    def test_llm_fallback_routes_paraphrase_and_still_enforces_safety_gates(self) -> None:
        self.sessions[1]["status"] = "idle"  # no single waiting session
        seen_calls: list[str] = []

        def fake_llm(text, sessions, decisions, active):
            seen_calls.append(text)
            if "stripe guy" in text:
                return {
                    "action": "steer",
                    "target_id": "cl-22222222",
                    "message": "run the migration tests",
                    "confidence": 0.91,
                }
            if "low conf" in text:
                return {
                    "action": "steer",
                    "target_id": "cl-22222222",
                    "message": "x",
                    "confidence": 0.4,
                }
            return {"action": "delegate", "confidence": 0.95}

        llm_router = VoiceSessionRouter(
            list_sessions=lambda: self.sessions,
            list_decisions=lambda: self.decisions,
            send_message=lambda row, txt, auth, sender: (
                self.sent_messages.append((row["id"], txt, auth)) or {"ok": True}
            ),
            llm_classifier=fake_llm,
            target_store=self.store,
            now=lambda: self.clock[0],
        )

        # Explicit fleet verb NEVER invokes LLM.
        self.assertEqual(llm_router.route("gpu sleep")["kind"], "delegate")
        self.assertEqual(seen_calls, [])

        # Low confidence falls back to delegate.
        self.assertEqual(llm_router.route("low conf paraphrase")["kind"], "delegate")
        self.assertEqual(self.sent_messages, [])

        # Ambient open-mic STILL blocked even when LLM is 0.91 confident.
        blocked = llm_router.route(
            "hey can the stripe guy run the migration tests", capture="open-mic"
        )
        self.assertEqual(blocked["kind"], "needs_confirmation")
        self.assertEqual(self.sent_messages, [])

        # Scoped awconnect STILL blocked from steering.
        scoped = llm_router.route(
            "hey can the stripe guy run the migration tests", authority="scoped"
        )
        self.assertEqual(scoped["kind"], "needs_owner")
        self.assertEqual(self.sent_messages, [])

        # Owner PTT routes cleanly to the paraphrased target!
        ok = llm_router.route(
            "hey can the stripe guy run the migration tests", capture="push-to-talk"
        )
        self.assertTrue(ok["ok"])
        self.assertEqual(ok["kind"], "steered")
        self.assertEqual(ok["target_session"]["id"], "cl-22222222")
        self.assertEqual(
            self.sent_messages[-1], ("cl-22222222", "run the migration tests", "owner")
        )

    def test_persona_home_queries_work_for_owner_and_scoped_awconnect(self) -> None:
        # Even with a pinned session, persona home queries are answered directly.
        self.store.set("ag-11111111", title="Voice mode polish", harness="antigravity")

        for phrase in ("where are my agents?", "persona homes"):
            for auth, surf in (("owner", "awdesk"), ("scoped", "awconnect")):
                res = self.router.route(phrase, authority=auth, surface=surf)
                self.assertTrue(res["ok"], f"failed for {phrase!r} ({auth})")
                self.assertEqual(res["kind"], "persona_homes")
                self.assertIn("aither on rtx-5090", res["spoken_reply"])
                self.assertIn("lyra on spark-dgx", res["spoken_reply"])

        q_one = self.router.route("where is Lyra?", authority="scoped", surface="awconnect")
        self.assertTrue(q_one["ok"])
        self.assertEqual(q_one["kind"], "persona_homes")
        self.assertIn("lyra is on spark-dgx", q_one["spoken_reply"])
        self.assertIn("qwen3-tts", q_one["spoken_reply"])

        q_dev = self.router.route("which device is aither on?")
        self.assertTrue(q_dev["ok"])
        self.assertEqual(q_dev["kind"], "persona_homes")
        self.assertIn("aither is on rtx-5090", q_dev["spoken_reply"])

        q_missing = self.router.route("where is atlas?")
        self.assertTrue(q_missing["ok"])
        self.assertEqual(q_missing["kind"], "persona_homes")
        self.assertEqual(q_missing["reason"], "persona-not-found")
        self.assertIn("atlas", q_missing["spoken_reply"])
        self.assertEqual(self.sent_messages, [])

    def test_persona_rebalance_is_owner_and_non_ambient_mic_gated(self) -> None:
        # Scoped awconnect caller MUST be refused.
        for phrase in ("rebalance personas", "redistribute agents", "move personas off the 5090"):
            scoped = self.router.route(phrase, authority="scoped", surface="awconnect")
            self.assertFalse(scoped["ok"])
            self.assertEqual(scoped["kind"], "needs_owner")
        self.assertEqual(self.rebalance_calls, 0)

        # Open-mic without speaker verification MUST fail closed.
        ambient = self.router.route(
            "rebalance personas", capture="open-mic", speaker_verified=False
        )
        self.assertFalse(ambient["ok"])
        self.assertEqual(ambient["kind"], "needs_confirmation")
        self.assertEqual(self.rebalance_calls, 0)

        # Owner push-to-talk succeeds and speaks migration count + homes.
        ok = self.router.route("move personas off the 5090", capture="push-to-talk")
        self.assertTrue(ok["ok"])
        self.assertEqual(ok["kind"], "persona_rebalanced")
        self.assertEqual(self.rebalance_calls, 1)
        self.assertEqual(ok["action_result"]["migration_count"], 1)
        self.assertEqual(ok["action_result"]["avoid_hint"], "5090")
        self.assertIn("1 migration", ok["spoken_reply"])
        self.assertIn("aither on spark-dgx", ok["spoken_reply"])
        self.assertIn("lyra on spark-dgx", ok["spoken_reply"])

        # Speaker-verified voice also passes the ambient gate.
        ok2 = self.router.route("redistribute agents", capture="open-mic", speaker_verified=True)
        self.assertTrue(ok2["ok"])
        self.assertEqual(ok2["kind"], "persona_rebalanced")
        self.assertEqual(self.rebalance_calls, 2)


class TestDaemonVoiceEndpoints(unittest.TestCase):
    def test_daemon_http_voice_route_and_pairing_boundary(self) -> None:
        import os
        from unittest import mock

        from fastapi.testclient import TestClient

        import adk.decisions.store as store_mod
        import adk.harnesses.daemon as daemon

        root_tok = "root-voice-test-token"
        with TemporaryDirectory() as tmp:
            env_overrides = {
                "AITHER_DECISIONS_DIR": str(Path(tmp) / "decisions"),
                "AITHER_STEER_DIR": str(Path(tmp) / "steer"),
                "AITHER_VOICE_TARGET_FILE": str(Path(tmp) / "voice-target.json"),
                "AITHER_PERSONA_HOMES_FILE": str(Path(tmp) / "persona-homes.json"),
                "AITHER_HARNESS_TOKEN": root_tok,
            }
            old_store = getattr(store_mod, "_STORE", None)
            old_principals = daemon.PRINCIPALS_PATH
            store_mod._STORE = None
            daemon.PRINCIPALS_PATH = Path(tmp) / "harness_tokens.json"
            try:
                with mock.patch.dict(os.environ, env_overrides, clear=False):
                    app = daemon.create_app(token=root_tok)
                    client = TestClient(app)
                    owner_h = {"Authorization": f"Bearer {root_tok}"}

                    # 1. Owner status query works over HTTP.
                    r = client.post(
                        "/voice/route", json={"text": "what's running?"}, headers=owner_h
                    )
                    self.assertEqual(r.status_code, 200, r.text)
                    self.assertEqual(r.json()["kind"], "status")

                    # 2. Active target set/get/clear works over HTTP.
                    r_set = client.post(
                        "/voice/active-target",
                        json={
                            "session_id": "ag-abc",
                            "title": "AG Session",
                            "harness": "antigravity",
                        },
                        headers=owner_h,
                    )
                    self.assertEqual(r_set.status_code, 200, r_set.text)
                    self.assertEqual(r_set.json()["active_target"]["session_id"], "ag-abc")

                    r_get = client.get("/voice/active-target", headers=owner_h)
                    self.assertEqual(r_get.json()["active_target"]["session_id"], "ag-abc")

                    r_clr = client.post(
                        "/voice/active-target", json={"clear": True}, headers=owner_h
                    )
                    self.assertIsNone(r_clr.json()["active_target"])

                    # 3. Paired awconnect token can call /voice/route for status,
                    #    NOT drive sessions.
                    pinned = "chrome-extension://hlmfknhcfhjjngckfpacgleffckpmphe"
                    loop = {"host": "127.0.0.1:8362", "origin": pinned}
                    started = client.post("/pair/start", headers=loop).json()
                    client.post("/pair/approve", json={"code": started["code"]}, headers=owner_h)
                    aw_tok = client.post(
                        "/pair/poll", json={"pair_id": started["pair_id"]}, headers=loop
                    ).json()["token"]
                    aw_h = {"Authorization": f"Bearer {aw_tok}"}

                    r_aw = client.post(
                        "/voice/route", json={"text": "what's running?"}, headers=aw_h
                    )
                    self.assertEqual(r_aw.status_code, 200, r_aw.text)
                    self.assertEqual(r_aw.json()["kind"], "status")

                    r_aw_spawn = client.post(
                        "/voice/route",
                        json={"text": "start a new claude session to wipe disk"},
                        headers=aw_h,
                    )
                    self.assertEqual(r_aw_spawn.status_code, 200)
                    self.assertEqual(r_aw_spawn.json()["kind"], "needs_owner")

                    # Direct session mutation routes remain strictly 403 for awconnect.
                    self.assertEqual(
                        client.post(
                            "/sessions/abc/input", json={"text": "hi"}, headers=aw_h
                        ).status_code,
                        403,
                    )

                    # 4. Shared PersonaDevicePlacer is wired into both /personas/* and /voice/route.
                    assign_res = client.post(
                        "/personas/assign",
                        json={
                            "persona": {
                                "persona_id": "lyra",
                                "needs_gpu": True,
                                "voice_tier": "clone",
                            },
                            "devices": [
                                {
                                    "node_id": "spark-dgx",
                                    "gpu_name": "NVIDIA GB10",
                                    "ram_gb": 121.0,
                                    "unified_memory": True,
                                    "tts_ready": True,
                                    "voice_engines": ["qwen3-tts", "kokoro"],
                                    "healthy": True,
                                }
                            ],
                        },
                        headers=owner_h,
                    )
                    self.assertEqual(assign_res.status_code, 200, assign_res.text)
                    self.assertEqual(assign_res.json()["decision"]["node_id"], "spark-dgx")

                    # Both owner and paired awconnect can ask where Lyra is via /voice/route.
                    for hdrs in (owner_h, aw_h):
                        v_where = client.post(
                            "/voice/route", json={"text": "where is lyra?"}, headers=hdrs
                        )
                        self.assertEqual(v_where.status_code, 200, v_where.text)
                        self.assertEqual(v_where.json()["kind"], "persona_homes")
                        self.assertIn("spark-dgx", v_where.json()["spoken_reply"])

                    # Paired awconnect can read GET /personas/homes, but cannot rebalance via voice.
                    r_homes = client.get("/personas/homes", headers=aw_h)
                    self.assertEqual(r_homes.status_code, 200, r_homes.text)
                    self.assertEqual(r_homes.json()["assignments"]["lyra"]["node_id"], "spark-dgx")

                    r_aw_rebal = client.post(
                        "/voice/route",
                        json={"text": "rebalance personas"},
                        headers=aw_h,
                    )
                    self.assertEqual(r_aw_rebal.status_code, 200, r_aw_rebal.text)
                    self.assertEqual(r_aw_rebal.json()["kind"], "needs_owner")
            finally:
                store_mod._STORE = old_store
                daemon.PRINCIPALS_PATH = old_principals


if __name__ == "__main__":
    unittest.main()
