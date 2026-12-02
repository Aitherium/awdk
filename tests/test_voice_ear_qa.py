"""Offline unit tests for awdk Ear QA wiring (voice.py, builtin_tools_voice.py, voice_agent.py).

    cd awdk && python3.11 -m pytest tests/test_voice_ear_qa.py -q
"""

from __future__ import annotations

import base64
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from adk.agent import AgentResponse
from adk.voice import (
    ServiceVoiceBackend,
    SynthesisResult,
    VoiceClient,
    default_ear_qa_policy,
    format_ear_correction,
    resolve_ear_qa_policy,
)
from adk.voice_agent import VoiceAgent


# ---------------------------------------------------------------------------
# Policy resolution & formatting
# ---------------------------------------------------------------------------

def test_ear_qa_policy_defaults_and_overrides(monkeypatch):
    monkeypatch.delenv("ADK_VOICE_EAR_QA", raising=False)
    monkeypatch.delenv("AITHER_VOICE_EAR_QA", raising=False)
    assert default_ear_qa_policy() == "off"
    assert resolve_ear_qa_policy() == "off"
    assert resolve_ear_qa_policy("gate_reroll") == "gate_reroll"

    monkeypatch.setenv("ADK_VOICE_EAR_QA", "async_audit")
    assert default_ear_qa_policy() == "async_audit"
    assert resolve_ear_qa_policy() == "async_audit"
    assert resolve_ear_qa_policy("off") == "off"


def test_format_ear_correction_skips_pass_and_unmeasured():
    assert format_ear_correction({"passed": True, "measured": True}) == ""
    assert format_ear_correction({"passed": False, "measured": False}) == ""
    msg = format_ear_correction(
        {
            "passed": False,
            "measured": True,
            "failed_tokens": ["AitherOS"],
            "digit_mismatches": ["8443!=8433"],
            "heard_phones": "aɪ ð ɚ",
            "repair_hint": "Say Aither O S",
        },
        text="AitherOS on 8443",
    )
    assert msg.startswith("[EAR_QA_SELF_CORRECTION]")
    assert "AitherOS" in msg
    assert "8443!=8433" in msg


# ---------------------------------------------------------------------------
# ServiceVoiceBackend HTTP wiring (/api/v1/synthesize + /phonemes/verify)
# ---------------------------------------------------------------------------

class _VoiceRecorder:
    def __init__(self) -> None:
        self.requests = []
        self.verify_status = 200
        self.verify_response = {
            "passed": True,
            "measured": True,
            "failed_tokens": [],
            "heard_phones": "eɪ θ ɚ",
            "heard_text": "AitherOS",
            "digit_mismatches": [],
            "latency_ms": 11.2,
            "repair_hint": "",
            "attempts": 1,
        }
        self.synth_verdict = {
            "passed": True,
            "measured": True,
            "mode": "gate_reroll",
            "attempts": 2,
            "failed_tokens": [],
            "heard_phones": "eɪ θ ɚ",
        }


class _VoiceHandler(BaseHTTPRequestHandler):
    rec: _VoiceRecorder

    def log_message(self, *args):
        pass

    def do_POST(self):  # noqa: N802
        n = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(n).decode("utf-8") or "{}")
        self.rec.requests.append((self.path, body))

        if self.path == "/api/v1/synthesize":
            resp_obj = {
                "audio": base64.b64encode(b"FAKE_WAV_BYTES").decode("ascii"),
            }
            if body.get("ear_qa") and body["ear_qa"] != "off":
                resp_obj["ear_verdict"] = dict(self.rec.synth_verdict)
            raw = json.dumps(resp_obj).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
            return

        if self.path == "/phonemes/verify":
            if self.rec.verify_status != 200:
                raw = b'{"detail":"not available"}'
                self.send_response(self.rec.verify_status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                return
            raw = json.dumps(self.rec.verify_response).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
            return

        self.send_response(404)
        self.end_headers()


@pytest.fixture()
def voice_server():
    rec = _VoiceRecorder()

    class Handler(_VoiceHandler):
        pass

    Handler.rec = rec
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield rec, f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()


@pytest.mark.asyncio
async def test_service_backend_passes_ear_qa_and_returns_verdict(voice_server, monkeypatch):
    rec, base = voice_server
    monkeypatch.setenv("ADK_VOICE_EAR_QA", "gate_reroll")

    be = ServiceVoiceBackend(base)
    res = await be.synthesize("AitherOS online", voice="aither", max_rerolls=2)
    assert res.success is True
    assert res.audio_data == b"FAKE_WAV_BYTES"
    assert res.ear_verdict is not None
    assert res.ear_verdict["passed"] is True
    assert res.ear_verdict["attempts"] == 2

    path, sent = rec.requests[-1]
    assert path == "/api/v1/synthesize"
    assert sent["ear_qa"] == "gate_reroll"
    assert sent["max_rerolls"] == 2


@pytest.mark.asyncio
async def test_service_backend_verify_audio_and_graceful_degradation(voice_server, tmp_path: Path):
    rec, base = voice_server
    wav = tmp_path / "clip.wav"
    wav.write_bytes(b"RIFF_CLIP")

    be = ServiceVoiceBackend(base)
    verdict = await be.verify_audio(str(wav), "AitherOS", engine="chatterbox")
    assert verdict["passed"] is True
    assert verdict["measured"] is True
    assert verdict["heard_phones"] == "eɪ θ ɚ"

    path, sent = rec.requests[-1]
    assert path == "/phonemes/verify"
    assert sent["expected_text"] == "AitherOS"
    assert sent["engine"] == "chatterbox"
    assert sent["filename"] == "clip.wav"
    assert base64.b64decode(sent["audio_base64"]) == b"RIFF_CLIP"

    # 503 degrades gracefully to measured=False, passed=True
    rec.verify_status = 503
    degraded = await be.verify_audio(str(wav), "AitherOS")
    assert degraded["passed"] is True
    assert degraded["measured"] is False
    assert any("503" in w for w in degraded.get("warnings", []))


@pytest.mark.asyncio
async def test_voice_client_custom_verifier_rerolls_in_gate_reroll_mode():
    calls = {"n": 0}

    def verifier(audio_bytes, expected_text, engine="", filename=""):
        calls["n"] += 1
        if calls["n"] == 1:
            return {
                "passed": False,
                "measured": True,
                "failed_tokens": ["AitherOS"],
                "heard_phones": "aɪ ð ɚ",
            }
        return {
            "passed": True,
            "measured": True,
            "failed_tokens": [],
            "heard_phones": "eɪ θ ɚ",
        }

    client = VoiceClient(backend="mock", ear_verifier=verifier)
    res = await client.synthesize("AitherOS ready", ear_qa="gate_reroll", max_rerolls=2)
    assert isinstance(res, SynthesisResult)
    assert res.success is True
    assert res.ear_verdict is not None
    assert res.ear_verdict["passed"] is True
    assert res.ear_verdict["attempts"] == 2
    assert calls["n"] == 2


# ---------------------------------------------------------------------------
# builtin_tools_voice: say_to_file + voice_verify + TOOL_CATEGORIES
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_say_to_file_returns_ear_verdict_and_correction(tmp_path: Path, monkeypatch):
    import adk.builtin_tools_voice as btv
    from adk.builtin_tools_voice import say_to_file

    def failing_verifier(audio_bytes, expected_text, engine="", filename=""):
        return {
            "passed": False,
            "measured": True,
            "failed_tokens": ["AitherOS"],
            "heard_phones": "iː ð ɚ",
            "heard_text": "ether OS",
            "digit_mismatches": ["8443!=8433"],
            "latency_ms": 15.0,
            "repair_hint": "Speak Aither O S on port eighty four forty three",
            "attempts": 1,
        }

    client = VoiceClient(backend="mock", ear_verifier=failing_verifier)
    monkeypatch.setattr(btv, "_voice_client", client)

    out_file = tmp_path / "spoken.wav"
    raw = await say_to_file(
        "AitherOS on port 8443",
        output_path=str(out_file),
        voice_id="aither",
        ear_qa="async_audit",
    )
    payload = json.loads(raw)
    assert payload["audio_path"] == str(out_file)
    assert out_file.exists()
    assert "ear_verdict" in payload
    assert payload["ear_verdict"]["passed"] is False
    assert payload["ear_verdict"]["failed_tokens"] == ["AitherOS"]
    assert payload["ear_verdict"]["digit_mismatches"] == ["8443!=8433"]
    assert "[EAR_QA_SELF_CORRECTION]" in payload["ear_correction"]


@pytest.mark.asyncio
async def test_voice_verify_tool_and_registration(tmp_path: Path, monkeypatch):
    import adk.builtin_tools_voice as btv
    from adk.builtin_tools_voice import voice_verify

    wav = tmp_path / "check.wav"
    wav.write_bytes(b"RIFF_DATA")

    def verifier(audio_bytes, expected_text, engine="", filename=""):
        assert audio_bytes == b"RIFF_DATA"
        assert filename == "check.wav"
        return {
            "passed": True,
            "measured": True,
            "failed_tokens": [],
            "heard_phones": "eɪ θ ɚ",
            "heard_text": expected_text,
            "digit_mismatches": [],
            "latency_ms": 9.5,
            "repair_hint": "",
            "attempts": 1,
        }

    client = VoiceClient(backend="mock", ear_verifier=verifier)
    monkeypatch.setattr(btv, "_voice_client", client)

    raw = await voice_verify(str(wav), "AitherOS", engine="chatterbox")
    verdict = json.loads(raw)
    assert verdict["passed"] is True
    assert verdict["measured"] is True
    assert verdict["heard_phones"] == "eɪ θ ɚ"

    empty_err = json.loads(await voice_verify(str(wav), "   "))
    assert "error" in empty_err

    # Verify voice_verify is registered in TOOL_CATEGORIES["voice"]
    from adk.builtin_tools import TOOL_CATEGORIES, _init_voice_tools
    TOOL_CATEGORIES.pop("voice", None)
    _init_voice_tools()
    tool_names = [fn.__name__ for fn in TOOL_CATEGORIES["voice"]]
    assert "voice_verify" in tool_names
    assert "say_to_file" in tool_names


# ---------------------------------------------------------------------------
# VoiceAgent duplex self-correction hook
# ---------------------------------------------------------------------------

class _FakeAgent:
    def __init__(self) -> None:
        self.name = "aither"
        self.prompts: list[str] = []

    async def chat(self, message: str, session_id=None, **kwargs) -> AgentResponse:
        self.prompts.append(message)
        if len(self.prompts) == 1:
            return AgentResponse(content="AitherCert runs on port 8443.")
        return AgentResponse(content="Apologies, Aither Cert runs on port eighty four forty three.")


@pytest.mark.asyncio
async def test_voice_agent_on_ear_correction_and_next_turn_injection():
    fake = _FakeAgent()
    events: list[dict] = []
    call_count = {"n": 0}

    def verifier(audio_bytes, expected_text, engine="", filename=""):
        call_count["n"] += 1
        if call_count["n"] == 1:
            return {
                "passed": False,
                "measured": True,
                "failed_tokens": ["AitherCert"],
                "digit_mismatches": ["8443!=8433"],
                "heard_phones": "aɪ ð ɚ",
                "repair_hint": "Say Aither Cert and eighty four forty three",
                "attempts": 1,
            }
        return {
            "passed": True,
            "measured": True,
            "failed_tokens": [],
            "digit_mismatches": [],
            "heard_phones": "eɪ θ ɚ",
            "attempts": 1,
        }

    async def on_correction(event: dict):
        events.append(event)

    va = VoiceAgent(
        agent=fake,
        voice_backend="mock",
        ear_qa="async_audit",
        ear_verifier=verifier,
        on_ear_correction=on_correction,
    )

    turn1 = await va.listen("test_check_port.wav")
    assert turn1.ok is True
    assert turn1.ear_verdict is not None
    assert turn1.ear_verdict["passed"] is False
    assert "[EAR_QA_SELF_CORRECTION]" in turn1.ear_correction
    assert len(events) == 1
    assert events[0]["event"] == "EAR_QA_SELF_CORRECTION"
    assert events[0]["verdict"]["failed_tokens"] == ["AitherCert"]

    # On the very next turn, VoiceAgent injects [EAR_QA_SELF_CORRECTION] into the prompt
    turn2 = await va.listen("test_repeat_that.wav")
    assert turn2.ok is True
    assert "[EAR_QA_SELF_CORRECTION]" in fake.prompts[1]
    assert "AitherCert" in fake.prompts[1]
    assert "8443!=8433" in fake.prompts[1]
    assert turn2.ear_verdict is not None
    assert turn2.ear_verdict["passed"] is True
    assert turn2.ear_correction == ""

    # Turn 3 has no stale correction left over
    await va.listen("test_all_good.wav")
    assert "[EAR_QA_SELF_CORRECTION]" not in fake.prompts[2]
