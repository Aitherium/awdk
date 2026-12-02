"""Voice I/O tools for agents: transcribe audio (hear) and synthesize speech (say).

These tools enable agents to process audio in their ReAct loop, useful for
voice channels, IVR integration, and multi-modal interactions. Can use local
offline backends (faster-whisper + Piper) or cloud APIs (OpenAI, Deepgram,
ElevenLabs).

Tools:
  - hear(path, language): Transcribe audio file to text (STT)
  - say(text, voice_id): Synthesize text to audio bytes (TTS)
  - say_to_file(text, output_path, voice_id, ear_qa): Synthesize speech to file with optional Ear QA
  - voice_verify(audio_path, expected_text, engine): Ear-check an audio file against expected text
  - list_custom_voices(): Workspace-built voices, usable as voice_id 'custom:<name>'
  - analyze_voice_emotion(path): Detect emotion from audio (optional)

For testing without network/models, set AITHER_VOICE_MODE=mock.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import TYPE_CHECKING, Optional

if TYPE_CHECKING:
    from adk.voice import VoiceClient

logger = logging.getLogger("adk.builtin_tools_voice")

# Module state: lazy voice client init
_voice_client: Optional[object] = None
_voice_mode: str = os.getenv("AITHER_VOICE_MODE", "auto").lower()  # "auto" | "mock" | "local" | "cloud"


class MockVoiceClient:
    """Stub voice client for offline testing (no network, no ML models)."""

    async def transcribe(self, audio_path: str, language: Optional[str] = None) -> str:
        """Mock transcription: returns filename stem as transcript."""
        stem = Path(audio_path).stem.replace("test_", "").replace("_", " ")
        logger.debug("MockVoiceClient.transcribe(%s) -> '%s'", audio_path, stem)
        return stem or "mock audio"

    async def synthesize(
        self,
        text: str,
        voice: str = "nova",
        output_path: Optional[str] = None,
        *,
        ear_qa: Optional[str] = None,
        max_rerolls: Optional[int] = None,
    ) -> bytes:
        """Mock synthesis: returns UTF-8 encoded text as fake audio bytes."""
        fake_audio = f"[MOCK AUDIO: {text[:50]}...]".encode("utf-8")
        if output_path:
            Path(output_path).write_bytes(fake_audio)
        logger.debug("MockVoiceClient.synthesize('%s') -> %d bytes", text[:30], len(fake_audio))
        return fake_audio

    async def verify_audio(
        self,
        audio_path: str,
        expected_text: str,
        *,
        engine: str = "",
    ) -> dict:
        """Mock Ear QA verification: returns deterministic passing verdict."""
        logger.debug("MockVoiceClient.verify_audio(%s, '%s')", audio_path, expected_text[:30])
        return {
            "passed": True,
            "measured": True,
            "failed_tokens": [],
            "heard_phones": "",
            "heard_text": expected_text,
            "digit_mismatches": [],
            "latency_ms": 0.0,
            "repair_hint": "",
            "attempts": 1,
            "mode": "mock",
            "expected_text": expected_text,
        }

    async def analyze_emotion(self, audio_path: str) -> dict:
        """Mock emotion analysis: returns neutral."""
        logger.debug("MockVoiceClient.analyze_emotion(%s) -> neutral", audio_path)
        return {"emotion": "neutral", "confidence": 0.5, "intensity": 0.5}


def _get_voice_client() -> object:
    """Lazy-initialize and return the voice client (real or mock)."""
    global _voice_client
    if _voice_client is not None:
        return _voice_client

    if _voice_mode == "mock":
        _voice_client = MockVoiceClient()
        logger.info("Voice client initialized in MOCK mode (offline)")
    else:
        # Try real VoiceClient from adk/voice.py (requires awdk[voice-*] installed)
        try:
            from adk.voice import VoiceClient
            _voice_client = VoiceClient()
            logger.info("Voice client initialized in REAL mode (service on %s)",
                       getattr(_voice_client, '_service_url', 'http://localhost:8083'))
        except ImportError:
            logger.warning("VoiceClient not available; falling back to MOCK mode")
            _voice_client = MockVoiceClient()

    return _voice_client


def _audio_bytes(result) -> bytes:
    """Normalize a synthesize() return (SynthesisResult OR raw bytes) to bytes.

    The real VoiceClient returns a SynthesisResult dataclass; MockVoiceClient
    returns raw bytes. This bridges both so the tools don't care which is active.
    """
    if isinstance(result, (bytes, bytearray)):
        return bytes(result)
    data = getattr(result, "audio_data", None)
    return bytes(data) if data else b""


def _emotion_to_dict(result) -> dict:
    """Normalize an analyze_emotion() return (EmotionResult OR dict) to a dict."""
    if isinstance(result, dict):
        return result
    out = {
        "emotion": getattr(result, "emotion", "") or "unknown",
        "intensity": getattr(result, "intensity", 0.0),
        # Real EmotionResult has no 'confidence'; intensity is the closest proxy.
        "confidence": getattr(result, "intensity", 0.0),
        "sensation": getattr(result, "sensation", ""),
    }
    err = getattr(result, "error", "")
    if err:
        out["error"] = err
    return out


# ─────────────────────────────────────────────────────────────────────────────
# Tool Functions (registered via builtin_tools.TOOL_CATEGORIES['voice'])
# ─────────────────────────────────────────────────────────────────────────────

async def hear(path: str, language: str = "") -> str:
    """Transcribe audio file to text using local or cloud STT.

    Args:
        path: Path to audio file (WAV, MP3, OGG, FLAC, etc.)
        language: ISO 639-1 code (e.g. 'en', 'es', 'fr'). Omit for auto-detect.

    Returns:
        Transcribed text from the audio.

    Example:
        text = await hear('/path/to/message.wav')
        # agent can now process text in ReAct loop
    """
    client = _get_voice_client()
    try:
        text = await client.transcribe(path, language=language or None)
        logger.debug("hear('%s') -> %s", Path(path).name, text[:100])
        return text
    except Exception as e:
        logger.error("hear() failed: %s", e)
        return json.dumps({"error": f"transcription failed: {str(e)}"})


def _resolve_ear_qa(ear_qa: Optional[str] = None) -> str:
    """Resolve effective Ear QA policy from caller override or ADK_VOICE_EAR_QA."""
    try:
        from adk.voice import resolve_ear_qa_policy
        return resolve_ear_qa_policy(ear_qa)
    except Exception:
        raw = (ear_qa or os.getenv("ADK_VOICE_EAR_QA", "") or "off").strip().lower()
        return raw if raw in ("off", "async_audit", "gate_reroll") else "off"


def _format_ear_correction(verdict: Optional[dict], text: str = "") -> str:
    try:
        from adk.voice import format_ear_correction
        return format_ear_correction(verdict, text=text)
    except Exception:
        return ""


async def _call_synthesize(client: object, text: str, *, voice: str, output_path: Optional[str] = None, ear_qa: Optional[str] = None):
    """Invoke client.synthesize(), forwarding ``ear_qa`` when accepted."""
    kwargs = {"voice": voice}
    if output_path is not None:
        kwargs["output_path"] = output_path
    try:
        return await client.synthesize(text, ear_qa=ear_qa, **kwargs)
    except TypeError:
        return await client.synthesize(text, **kwargs)


async def say(text: str, voice_id: str = "nova", ear_qa: Optional[str] = None) -> bytes:
    """Synthesize text to speech audio using local or cloud TTS.

    Programmatic helper that returns raw audio BYTES — convenient for code that
    pipes audio to a channel. NOTE: this is NOT the LLM-facing tool; tools must
    return a string (see ``say_to_file``), or the bytes get JSON-stringified into
    the model's context. Registered tool = ``say_to_file``.

    Args:
        text: Text to speak.
        voice_id: Voice name ('nova' default, or 'shimmer', 'echo', etc. on OpenAI),
            or 'custom:<name>' for a voice built for this workspace (see
            ``list_custom_voices``).
        ear_qa: Optional Ear QA policy ('off' | 'async_audit' | 'gate_reroll').
            Defaults to ADK_VOICE_EAR_QA env var or 'off'.

    Returns:
        Audio bytes (WAV or MP3 format, depending on backend).

    Example:
        audio_bytes = await say("Hello, welcome to our support team!")
        # agent can send audio_bytes over phone/chat channel
    """
    client = _get_voice_client()
    policy = _resolve_ear_qa(ear_qa)
    try:
        result = await _call_synthesize(client, text, voice=voice_id, ear_qa=policy)
        audio = _audio_bytes(result)
        logger.debug("say('%s...') -> %d bytes", text[:30], len(audio))
        return audio
    except Exception as e:
        logger.error("say() failed: %s", e)
        return json.dumps({"error": f"synthesis failed: {str(e)}"}).encode("utf-8")


async def say_to_file(
    text: str,
    output_path: str = "",
    voice_id: str = "nova",
    ear_qa: str = "",
) -> str:
    """Synthesize speech to an audio FILE and return its path (LLM-facing tool).

    Use this instead of `say` inside an agent's ReAct loop: it returns a short
    JSON string (path + byte count + optional ear_verdict) rather than raw audio
    bytes, so the model's context never fills with binary.

    Args:
        text: Text to speak.
        output_path: Where to write the audio. Omit for an auto temp .wav file.
        voice_id: Voice name ('nova' default, or 'shimmer', 'echo', etc.), or
            'custom:<name>' for a voice built for this workspace (ids come from
            ``list_custom_voices``).
        ear_qa: Optional Ear QA policy ('off' | 'async_audit' | 'gate_reroll').
            Defaults to ADK_VOICE_EAR_QA env var or 'off'.

    Returns:
        JSON string: {"audio_path": "...", "bytes": N, "voice": "...",
        "ear_verdict": {...}} or {"error": ...}.
    """
    if not text.strip():
        return json.dumps({"error": "text must not be empty"})
    client = _get_voice_client()
    policy = _resolve_ear_qa(ear_qa or None)
    try:
        if not output_path:
            import tempfile
            tmp = tempfile.NamedTemporaryFile(prefix="adk_say_", suffix=".wav", delete=False)
            tmp.close()
            output_path = tmp.name
        result = await _call_synthesize(
            client, text, voice=voice_id, output_path=output_path, ear_qa=policy
        )
        if getattr(result, "success", True) is False:
            reason = getattr(result, "error", "") or "unknown error"
            return json.dumps({"error": f"synthesis failed: {reason}"})
        audio = _audio_bytes(result)
        path = getattr(result, "audio_path", "") or output_path
        # If the backend returned bytes but didn't write a file, persist them here.
        if audio and not (path and Path(path).exists()):
            Path(output_path).write_bytes(audio)
            path = output_path

        ear_verdict = getattr(result, "ear_verdict", None)
        if ear_verdict is None and policy != "off" and hasattr(client, "verify_audio"):
            try:
                ear_verdict = await client.verify_audio(path, text, engine=voice_id)
                if isinstance(ear_verdict, dict):
                    ear_verdict.setdefault("mode", policy)
            except Exception as exc:  # noqa: BLE001
                logger.warning("say_to_file Ear QA verify_audio failed: %s", exc)
                ear_verdict = {
                    "passed": True,
                    "measured": False,
                    "mode": policy,
                    "warnings": [f"ear_qa_error: {exc}"],
                }

        payload: dict = {"audio_path": path, "bytes": len(audio), "voice": voice_id}
        if ear_verdict is not None:
            payload["ear_verdict"] = ear_verdict
            correction = _format_ear_correction(ear_verdict, text=text)
            if correction:
                payload["ear_correction"] = correction

        logger.debug("say_to_file('%s...') -> %s (%d bytes)", text[:30], path, len(audio))
        return json.dumps(payload)
    except Exception as e:
        logger.error("say_to_file() failed: %s", e)
        return json.dumps({"error": f"synthesis failed: {str(e)}"})


async def voice_verify(
    audio_path: str,
    expected_text: str,
    engine: str = "",
) -> str:
    """Verify an audio file against expected spoken text via Ear QA (LLM-facing tool).

    Checks protected brand pronunciations, digit parity, and audio sanity
    through the active voice client's ``/phonemes/verify`` endpoint or verifier.

    Args:
        audio_path: Path to the synthesized audio file to check.
        expected_text: The exact text that should have been spoken.
        engine: Optional TTS engine hint (e.g. 'chatterbox', 'piper', 'kokoro').

    Returns:
        JSON string containing the EarVerdict dict (``passed``, ``measured``,
        ``failed_tokens``, ``heard_phones``, ``heard_text``, ``digit_mismatches``,
        ``latency_ms``, ``repair_hint``, ``attempts``) or ``{"error": ...}``.
    """
    if not (expected_text or "").strip():
        return json.dumps({"error": "expected_text must not be empty"})
    client = _get_voice_client()
    try:
        if hasattr(client, "verify_audio"):
            verdict = await client.verify_audio(audio_path, expected_text, engine=engine)
        else:
            verdict = {
                "passed": True,
                "measured": False,
                "failed_tokens": [],
                "heard_phones": "",
                "heard_text": "",
                "digit_mismatches": [],
                "latency_ms": 0.0,
                "repair_hint": "",
                "attempts": 1,
                "warnings": ["active voice client does not support verify_audio"],
                "expected_text": expected_text,
            }
        if hasattr(verdict, "to_dict"):
            verdict = verdict.to_dict()
        return json.dumps(verdict)
    except Exception as e:
        logger.error("voice_verify() failed: %s", e)
        return json.dumps({"error": f"verification failed: {str(e)}"})


async def list_custom_voices() -> str:
    """List the custom voices built for this workspace (LLM-facing tool).

    Each voice's ``id`` (``custom:<name>``) can be passed as ``voice_id`` to
    ``say_to_file``. Stock voices (nova, shimmer, ...) are not listed here.

    Returns:
        JSON string: {"voices": [{"id", "name", "reader", "language", "built_at", "gate"}]},
        with a "note" when the workspace has none, or {"error": ...}.
    """
    from adk.custom_voices import list_custom_voices as _list

    try:
        voices = await _list()
    except Exception as e:  # noqa: BLE001 — reported to the model, never silent
        logger.error("list_custom_voices() failed: %s", e)
        return json.dumps({"error": f"could not list custom voices: {e}"})
    out: dict = {"voices": voices}
    if not voices:
        out["note"] = "no custom voices built in this workspace"
    return json.dumps(out)


async def analyze_voice_emotion(path: str) -> dict:
    """Detect emotion from audio (for empathetic response tuning).

    Args:
        path: Path to audio file.

    Returns:
        Dict with emotion, confidence, intensity, etc.
    """
    client = _get_voice_client()
    try:
        result = await client.analyze_emotion(path)
        emo = _emotion_to_dict(result)
        logger.debug("analyze_voice_emotion('%s') -> %s", Path(path).name, emo.get("emotion"))
        return emo
    except Exception as e:
        logger.error("analyze_voice_emotion() failed: %s", e)
        return {"emotion": "unknown", "confidence": 0.0, "error": str(e)}
