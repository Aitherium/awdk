"""VoiceAgent — give any AitherAgent ears and a mouth.

Wraps :class:`adk.agent.AitherAgent` so a turn can start from audio and end in
audio, while the agent's own ReAct loop stays *text-only* (so every LLM provider
works — Anthropic, DeepSeek, local vLLM, etc.). The flow is:

    audio --(STT)--> text --> agent.chat() --> reply text --(TTS)--> audio

The STT/TTS engine is the pluggable :mod:`adk.voice` backend, selected by
``AITHER_VOICE_BACKEND`` (service | openai | sarvam | local | mock).

Usage:
    from adk.voice_agent import VoiceAgent

    va = VoiceAgent("lyra")                       # any identity
    out = await va.listen("caller.wav")           # transcribe -> chat -> synthesize
    print(out.transcript, "->", out.reply)
    open("reply.wav", "wb").write(out.reply_audio)

    # Text-in / audio-out, or audio-in / text-out:
    audio = await va.speak("Your order has shipped.")
    text  = await va.transcribe("voice_note.ogg")

This is complementary to the builtin ``hear`` / ``say`` *tools* (which let the
LLM invoke STT/TTS mid-loop). Use VoiceAgent when YOU own the audio I/O at the
edge (a phone call, a voice note); use the tools when the MODEL should decide.
"""

from __future__ import annotations

import inspect
import logging
from dataclasses import dataclass
from typing import Any, Callable

from adk.agent import AgentResponse, AitherAgent
from adk.voice import (
    EmotionResult,
    SynthesisResult,
    TranscriptionResult,
    VoiceClient,
    awzeal_duplex_url,
    format_ear_correction,
    get_voice_client,
    resolve_ear_qa_policy,
)

logger = logging.getLogger("adk.voice_agent")


@dataclass
class VoiceTurn:
    """Outcome of one audio→agent→audio turn."""
    transcript: str = ""
    reply: str = ""
    reply_audio: bytes = b""
    reply_audio_path: str = ""
    emotion: str = ""
    response: AgentResponse | None = None
    error: str = ""
    ok: bool = False
    ear_verdict: dict | None = None
    ear_correction: str = ""


class VoiceAgent:
    """An AitherAgent that can listen and speak.

    Args:
        name: agent identity name (passed to AitherAgent).
        voice_backend: explicit ``adk.voice`` backend; else AITHER_VOICE_BACKEND.
        voice_service_url: pin the ``service`` backend to this URL (back-compat).
        default_voice: TTS voice id for synthesized replies.
        detect_emotion: if True, analyze caller emotion and steer the reply tone.
        ear_qa: optional Ear QA policy ('off' | 'async_audit' | 'gate_reroll');
            defaults to ADK_VOICE_EAR_QA or 'off'.
        ear_verifier: optional Ear QA verifier callable/object passed to VoiceClient.
        on_ear_correction: optional sync or async callback invoked with a structured
            correction event dict when Ear QA flags a mispronunciation or digit slip.
        duplex_url: optional WebSocket (or HTTP base) URL for kernel awzeal
            ``WS /v1/audio/duplex``; defaults to ``awzeal_duplex_url()``.
        agent: an existing AitherAgent to wrap (overrides name/agent_kwargs).
        **agent_kwargs: forwarded to AitherAgent(name, ...).
    """

    def __init__(
        self,
        name: str | None = None,
        *,
        voice_backend: str = "",
        voice_service_url: str = "",
        default_voice: str = "nova",
        detect_emotion: bool = False,
        ear_qa: str | None = None,
        ear_verifier: Callable[..., Any] | None = None,
        on_ear_correction: Callable[[dict[str, Any]], Any] | None = None,
        duplex_url: str | None = None,
        agent: AitherAgent | None = None,
        **agent_kwargs,
    ):
        self._agent = agent or AitherAgent(name, **agent_kwargs)
        self.name = self._agent.name
        self._default_voice = default_voice
        self._detect_emotion = detect_emotion
        self._ear_qa = ear_qa
        self._on_ear_correction = on_ear_correction
        self._duplex_url_override = duplex_url
        self._pending_ear_correction: str = ""
        self.ear_corrections: list[dict[str, Any]] = []
        if voice_service_url or voice_backend or ear_verifier is not None:
            self._voice: VoiceClient = VoiceClient(
                service_url=voice_service_url,
                backend=voice_backend,
                ear_qa=ear_qa,
                ear_verifier=ear_verifier,
            )
        else:
            self._voice = get_voice_client()

    @property
    def agent(self) -> AitherAgent:
        """The wrapped AitherAgent (for direct .chat(), tool registration, etc.)."""
        return self._agent

    @property
    def voice(self) -> VoiceClient:
        return self._voice

    @property
    def duplex_url(self) -> str:
        """Resolved kernel awzeal ``WS /v1/audio/duplex`` URL for real-time duplex voice."""
        return awzeal_duplex_url(self._duplex_url_override)

    def duplex_client(
        self,
        *,
        voice: str | None = None,
        ear_qa: str | None = None,
        return_phonemes: bool = True,
        barge_in: bool = True,
        connect: bool = False,
        **kwargs: Any,
    ) -> Any:
        """Construct (and optionally connect) an ``awvoice.AwzealDuplexClient`` for this agent."""
        try:
            from awvoice.duplex import AwzealDuplexClient
        except ImportError as exc:
            raise ImportError(
                "awvoice.duplex.AwzealDuplexClient is not available in the installed awvoice "
                "package; upgrade awvoice or use VoiceAgent.transcribe()/speak() instead."
            ) from exc

        chosen_voice = voice or self._default_voice
        policy = resolve_ear_qa_policy(ear_qa if ear_qa is not None else self._ear_qa)
        client = AwzealDuplexClient(
            url=self.duplex_url,
            voice=chosen_voice,
            ear_qa=policy,
            return_phonemes=return_phonemes,
            barge_in=barge_in,
            **kwargs,
        )
        if connect:
            client.connect()
        return client

    # ── primitives ────────────────────────────────────────────────────────────

    async def transcribe(self, audio: str | bytes, language: str | None = None) -> TranscriptionResult:
        """Audio → text."""
        return await self._voice.transcribe(audio, language=language)

    async def speak(
        self,
        text: str,
        output_path: str | None = None,
        voice: str | None = None,
        *,
        ear_qa: str | None = None,
    ) -> SynthesisResult:
        """Text → audio (with optional Ear QA verification and self-correction hook)."""
        policy = resolve_ear_qa_policy(ear_qa if ear_qa is not None else self._ear_qa)
        chosen_voice = voice or self._default_voice
        tts = await self._voice.synthesize(
            text,
            voice=chosen_voice,
            output_path=output_path,
            ear_qa=policy,
        )
        if tts.success and policy != "off" and tts.ear_verdict is None:
            tts.ear_verdict = await self._voice.verify_audio(
                tts.audio_data or tts.audio_path,
                text,
                engine=chosen_voice,
            )
            if isinstance(tts.ear_verdict, dict):
                tts.ear_verdict.setdefault("mode", policy)
        await self._handle_ear_verdict(tts.ear_verdict, text)
        return tts

    async def verify_audio(
        self,
        audio: str | bytes,
        expected_text: str,
        *,
        engine: str = "",
    ) -> dict:
        """Ear-check ``audio`` (path or bytes) against ``expected_text``."""
        return await self._voice.verify_audio(audio, expected_text, engine=engine)

    async def feel(self, audio: str | bytes) -> EmotionResult:
        """Audio → vocal emotion (backend-dependent)."""
        return await self._voice.analyze_emotion(audio)

    async def _handle_ear_verdict(self, verdict: dict | None, spoken_text: str) -> str:
        """Queue next-turn self-correction and invoke ``on_ear_correction`` on FAIL."""
        correction = format_ear_correction(verdict, text=spoken_text)
        if not correction:
            return ""
        event = {
            "event": "EAR_QA_SELF_CORRECTION",
            "message": correction,
            "spoken_text": spoken_text,
            "verdict": dict(verdict or {}),
        }
        self._pending_ear_correction = correction
        self.ear_corrections.append(event)
        if self._on_ear_correction is not None:
            try:
                res = self._on_ear_correction(event)
                if inspect.isawaitable(res):
                    await res
            except Exception as exc:  # noqa: BLE001 - never break audio turn on callback error
                logger.warning("VoiceAgent on_ear_correction callback failed: %s", exc)
        return correction

    # ── full turn ───────────────────────────────────────────────────────────────

    async def listen(
        self,
        audio: str | bytes,
        *,
        language: str | None = None,
        synthesize: bool = True,
        output_path: str | None = None,
        session_id: str | None = None,
        ear_qa: str | None = None,
        **chat_kwargs,
    ) -> VoiceTurn:
        """Run one full turn: transcribe → chat → (optionally) synthesize.

        Args:
            audio: input audio path or raw bytes.
            language: optional STT language hint.
            synthesize: if True, synthesize the agent's reply to audio.
            output_path: optional path to write the reply audio to.
            session_id: conversation/session id forwarded to chat().
            ear_qa: optional Ear QA policy override for this turn's reply.
            **chat_kwargs: extra kwargs forwarded to AitherAgent.chat().

        Returns:
            VoiceTurn with transcript, reply, reply_audio, emotion, ear_verdict, ok/error.
        """
        turn = VoiceTurn()

        stt = await self._voice.transcribe(audio, language=language)
        if not stt.success or not stt.text.strip():
            turn.error = stt.error or "empty transcript"
            logger.warning("VoiceAgent.listen transcription failed: %s", turn.error)
            return turn
        turn.transcript = stt.text

        if self._detect_emotion:
            emo = await self._voice.analyze_emotion(audio)
            if emo.success and emo.emotion:
                turn.emotion = emo.emotion

        prompt = turn.transcript
        if turn.emotion:
            # Steer tone without polluting the transcript the agent reasons over.
            prompt = (
                f"{prompt}\n\n"
                f"[voice context: the speaker sounds {turn.emotion}; "
                f"respond with appropriate tone and empathy]"
            )
        if self._pending_ear_correction:
            # Inject pending Ear QA self-correction signal so the agent can correct aloud.
            prompt = f"{prompt}\n\n{self._pending_ear_correction}"
            self._pending_ear_correction = ""

        try:
            resp = await self._agent.chat(prompt, session_id=session_id, **chat_kwargs)
        except Exception as exc:  # noqa: BLE001 - reported on the turn, never raised
            turn.error = f"agent chat failed: {exc}"
            logger.error(turn.error)
            return turn

        turn.response = resp
        turn.reply = resp.content or ""

        if synthesize and turn.reply.strip():
            tts = await self.speak(
                turn.reply,
                output_path=output_path,
                voice=self._default_voice,
                ear_qa=ear_qa,
            )
            if tts.success:
                turn.reply_audio = tts.audio_data
                turn.reply_audio_path = tts.audio_path
                turn.ear_verdict = tts.ear_verdict
                turn.ear_correction = format_ear_correction(tts.ear_verdict, text=turn.reply)
            else:
                logger.warning("VoiceAgent.listen synthesis failed: %s", tts.error)

        turn.ok = True
        return turn
