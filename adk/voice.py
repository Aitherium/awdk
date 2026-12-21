"""Voice — pluggable STT / TTS / emotion for agents.

A single, self-contained voice layer with swappable backends, so DaoOS agents
get speech-to-text and text-to-speech WITHOUT requiring the monorepo AitherVoice
service. The backend is chosen by ``AITHER_VOICE_BACKEND``:

    service   AitherVoice HTTP service on :8083 (default — preserves prior behaviour)
    openai    OpenAI Whisper (STT) + TTS                         [needs: openai]
    sarvam    Sarvam.ai STT/TTS (Indian languages)               [no extra dep]
    local     faster-whisper (STT) + Piper (TTS), fully offline  [needs: voice-local]
    mock      deterministic stub for tests / air-gapped demos
    auto      service if AITHER_VOICE_URL set, else openai if OPENAI_API_KEY,
              else local if faster-whisper installed, else service

Public API (stable — do not break):
    from adk.voice import (
        VoiceClient, get_voice_client, get_voice_backend,
        hear, say, feel,
        TranscriptionResult, SynthesisResult, EmotionResult,
    )

Usage:
    client = get_voice_client()                      # uses AITHER_VOICE_BACKEND
    result = await client.transcribe("recording.wav")
    print(result.text)

    out = await client.synthesize("Hello world", voice="nova")
    open("out.wav", "wb").write(out.audio_data)

    text  = await hear("recording.wav")              # convenience
    audio = await say("Hello world")
    mood  = await feel("recording.wav")
"""

from __future__ import annotations

import asyncio
import base64
import inspect
import logging
import os
import time
import urllib.parse
from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional

import httpx

logger = logging.getLogger("adk.voice")

_DEFAULT_SERVICE_URL = "http://localhost:8083"
_DEFAULT_VOICE = "nova"
_DEFAULT_AWZEAL_DUPLEX_URL = "ws://127.0.0.1:8098/v1/audio/duplex"
_TIMEOUT_SECONDS = 30.0
EAR_QA_POLICIES = ("off", "async_audit", "gate_reroll")


def awzeal_duplex_url(base_url: str | None = None) -> str:
    """Resolve the kernel awzeal ``WS /v1/audio/duplex`` URL.

    Resolution order: explicit ``base_url`` -> ``AITHER_AWZEAL_DUPLEX_URL`` ->
    ``AITHER_AWZEAL_AUDIO_URL`` -> ``ws://127.0.0.1:8098/v1/audio/duplex``.
    HTTP(S) schemes are converted to WS(S) and bare/``/v1``/``/v1/audio`` paths
    are normalized to ``/v1/audio/duplex``.
    """
    raw = (
        (base_url or "").strip()
        or os.getenv("AITHER_AWZEAL_DUPLEX_URL", "").strip()
        or os.getenv("AITHER_AWZEAL_AUDIO_URL", "").strip()
        or _DEFAULT_AWZEAL_DUPLEX_URL
    )
    if "://" not in raw:
        raw = "ws://" + raw
    parsed = urllib.parse.urlsplit(raw)
    scheme = (parsed.scheme or "ws").lower()
    if scheme == "http":
        scheme = "ws"
    elif scheme == "https":
        scheme = "wss"
    path = parsed.path or ""
    trimmed = path.rstrip("/")
    if trimmed in ("", "/v1", "/v1/audio"):
        path = "/v1/audio/duplex"
    return urllib.parse.urlunsplit((scheme, parsed.netloc, path, parsed.query, ""))


def default_ear_qa_policy() -> str:
    """Return the default Ear QA policy from ``ADK_VOICE_EAR_QA`` (fallback ``off``)."""
    raw = (
        os.getenv("ADK_VOICE_EAR_QA", "")
        or os.getenv("AITHER_VOICE_EAR_QA", "")
    ).strip().lower()
    if raw in EAR_QA_POLICIES:
        return raw
    if raw in ("none", "false", "0", "disabled", ""):
        return "off"
    logger.warning("Unknown ADK_VOICE_EAR_QA policy %r; defaulting to 'off'", raw)
    return "off"


def resolve_ear_qa_policy(ear_qa: str | None = None) -> str:
    """Resolve explicit caller ``ear_qa`` override or env default."""
    if ear_qa is None or not str(ear_qa).strip():
        return default_ear_qa_policy()
    raw = str(ear_qa).strip().lower()
    if raw in EAR_QA_POLICIES:
        return raw
    if raw in ("none", "false", "0", "disabled"):
        return "off"
    logger.warning("Unknown ear_qa policy %r; defaulting to 'off'", ear_qa)
    return "off"


def format_ear_correction(verdict: dict | None, text: str = "") -> str:
    """Render an ``[EAR_QA_SELF_CORRECTION]`` prompt line for a measured Ear QA failure."""
    if not isinstance(verdict, dict):
        return ""
    if not verdict.get("measured", True) or verdict.get("passed", True):
        return ""
    parts = ["[EAR_QA_SELF_CORRECTION]"]
    spoken = (text or verdict.get("expected_text") or "").strip()
    if spoken:
        parts.append(f"spoken={spoken!r}")
    failed_tokens = verdict.get("failed_tokens") or []
    if failed_tokens:
        parts.append("failed_tokens=" + ", ".join(str(t) for t in failed_tokens))
    digit_mismatches = verdict.get("digit_mismatches") or []
    if digit_mismatches:
        parts.append("digit_mismatches=" + ", ".join(str(d) for d in digit_mismatches))
    heard_phones = verdict.get("heard_phones") or ""
    if heard_phones:
        parts.append(f"heard_phones={heard_phones!r}")
    heard_text = verdict.get("heard_text") or ""
    if heard_text:
        parts.append(f"heard_text={heard_text!r}")
    repair_hint = verdict.get("repair_hint") or ""
    if repair_hint:
        parts.append(f"repair_hint={repair_hint!r}")
    parts.append("Briefly correct any mispronounced name or number aloud on your next turn.")
    return " ".join(parts)

_AVAILABLE_VOICES = [
    {"id": "alloy", "name": "Alloy", "description": "Neutral and balanced"},
    {"id": "echo", "name": "Echo", "description": "Warm and resonant"},
    {"id": "fable", "name": "Fable", "description": "Expressive storyteller"},
    {"id": "nova", "name": "Nova", "description": "Clear and friendly"},
    {"id": "onyx", "name": "Onyx", "description": "Deep and authoritative"},
    {"id": "shimmer", "name": "Shimmer", "description": "Bright and energetic"},
]


# ─────────────────────────────────────────────────────────────────────────────
# Result types (stable shapes — consumed across the kit)
# ─────────────────────────────────────────────────────────────────────────────

@dataclass
class TranscriptionResult:
    """Result from speech-to-text transcription."""
    success: bool
    text: str = ""
    language: str = ""
    duration_seconds: float = 0.0
    error: str = ""


@dataclass
class SynthesisResult:
    """Result from text-to-speech synthesis."""
    success: bool
    audio_path: str = ""
    audio_data: bytes = b""
    error: str = ""
    ear_verdict: dict | None = None


@dataclass
class EmotionResult:
    """Result from vocal emotion analysis."""
    success: bool
    emotion: str = ""
    intensity: float = 0.0
    sensation: str = ""
    error: str = ""


def _read_audio(audio: str | bytes) -> tuple[bytes, str]:
    """Normalize an audio arg to (bytes, filename). Raises FileNotFoundError."""
    if isinstance(audio, (bytes, bytearray)):
        return bytes(audio), "audio.wav"
    path = Path(audio)
    if not path.exists():
        raise FileNotFoundError(f"Audio file not found: {audio}")
    return path.read_bytes(), path.name


# ─────────────────────────────────────────────────────────────────────────────
# Backend interface
# ─────────────────────────────────────────────────────────────────────────────

class VoiceBackend(ABC):
    """Abstract STT/TTS backend (mirrors the LLMProvider pattern)."""

    name: str = "base"

    @abstractmethod
    async def transcribe(
        self, audio: str | bytes, language: str | None = None
    ) -> TranscriptionResult:
        """Convert audio (file path or raw bytes) to text."""
        ...

    @abstractmethod
    async def synthesize(
        self,
        text: str,
        voice: str = _DEFAULT_VOICE,
        output_path: str | None = None,
        *,
        ear_qa: str | None = None,
        max_rerolls: int | None = None,
    ) -> SynthesisResult:
        """Convert text to speech audio."""
        ...

    async def verify_audio(
        self, audio: str | bytes, expected_text: str, *, engine: str = ""
    ) -> dict:
        """Optional Ear QA verification against expected text."""
        return {
            "passed": True,
            "measured": False,
            "failed_tokens": [],
            "heard_phones": "",
            "heard_text": "",
            "digit_mismatches": [],
            "latency_ms": 0.0,
            "repair_hint": "",
            "attempts": 1,
            "warnings": [f"ear_qa not supported by '{self.name}' backend"],
            "expected_text": expected_text,
        }

    async def analyze_emotion(self, audio: str | bytes) -> EmotionResult:
        """Optional vocal-emotion analysis. Default: unsupported."""
        return EmotionResult(success=False, error=f"emotion analysis not supported by '{self.name}' backend")

    async def status(self) -> dict:
        """Backend health/info."""
        return {"status": "ok", "backend": self.name}

    def available_voices(self) -> list[dict]:
        return list(_AVAILABLE_VOICES)


# ─────────────────────────────────────────────────────────────────────────────
# Backend: AitherVoice HTTP service (:8083) — backward-compatible default
# ─────────────────────────────────────────────────────────────────────────────

class ServiceVoiceBackend(VoiceBackend):
    """HTTP client to the AitherVoice service (STT/TTS/emotion)."""

    name = "service"

    def __init__(self, service_url: str = ""):
        self._url = (
            service_url
            or os.getenv("AITHER_VOICE_URL", "")
            or _DEFAULT_SERVICE_URL
        ).rstrip("/")

    @staticmethod
    def _is_awzeal_url(url: str) -> bool:
        parsed = urllib.parse.urlsplit(url)
        path = (parsed.path or "").rstrip("/")
        if parsed.port == 8098:
            return True
        if path in ("/v1/audio", "/v1/audio/transcriptions"):
            return True
        env_awz = os.getenv("AITHER_AWZEAL_AUDIO_URL", "").strip().rstrip("/")
        if env_awz and url.rstrip("/") == env_awz:
            return True
        return False

    @staticmethod
    def _resolve_awzeal_stt_url(url: str) -> str:
        clean = url.rstrip("/")
        path = (urllib.parse.urlsplit(clean).path or "").rstrip("/")
        if path.endswith("/v1/audio/transcriptions"):
            return clean
        if path.endswith("/v1/audio"):
            return f"{clean}/transcriptions"
        if path.endswith("/v1"):
            return f"{clean}/audio/transcriptions"
        return f"{clean}/v1/audio/transcriptions"

    @staticmethod
    def _parse_transcription_body(body: Any, fallback_lang: str | None) -> TranscriptionResult:
        if not isinstance(body, dict):
            return TranscriptionResult(success=False, error="Invalid transcription JSON response")
        if body.get("success") is False:
            return TranscriptionResult(
                success=False,
                text=str(body.get("text") or ""),
                language=str(body.get("language") or fallback_lang or ""),
                error=str(body.get("error") or "transcription failed"),
            )
        dur = body.get("duration_seconds")
        if dur is None:
            dur = body.get("duration")
        try:
            dur_f = float(dur) if dur is not None else 0.0
        except (TypeError, ValueError):
            dur_f = 0.0
        return TranscriptionResult(
            success=True,
            text=str(body.get("text") or ""),
            language=str(body.get("language") or fallback_lang or ""),
            duration_seconds=dur_f,
        )

    async def transcribe(self, audio: str | bytes, language: str | None = None) -> TranscriptionResult:
        try:
            data_bytes, filename = _read_audio(audio)
        except FileNotFoundError as exc:
            return TranscriptionResult(success=False, error=str(exc))

        b64_payload: dict[str, Any] = {
            "audio_base64": base64.b64encode(data_bytes).decode("ascii"),
            "filename": filename,
        }
        if language:
            b64_payload["language"] = language

        parsed = urllib.parse.urlsplit(self._url)
        path = (parsed.path or "").rstrip("/")
        try:
            async with httpx.AsyncClient(timeout=_TIMEOUT_SECONDS) as client:
                # 1. Kernel awzeal (:8098 / /v1/audio/transcriptions)
                if self._is_awzeal_url(self._url):
                    awz_payload = dict(b64_payload)
                    awz_payload["response_format"] = "verbose_json"
                    resp = await client.post(
                        self._resolve_awzeal_stt_url(self._url),
                        json=awz_payload,
                    )
                    if resp.status_code == 200:
                        return self._parse_transcription_body(resp.json(), language)
                    return TranscriptionResult(
                        success=False,
                        error=f"Service returned {resp.status_code}: {resp.text[:200]}",
                    )

                # 2. AitherVoice (:8084 or explicit /transcribe/base64 / /voice/transcribe/base64)
                if path.endswith("/transcribe/base64") or path.endswith("/voice/transcribe/base64"):
                    resp = await client.post(self._url, json=b64_payload)
                    if resp.status_code == 200:
                        return self._parse_transcription_body(resp.json(), language)
                    return TranscriptionResult(
                        success=False,
                        error=f"Service returned {resp.status_code}: {resp.text[:200]}",
                    )
                if parsed.port == 8084 or path.endswith("/voice"):
                    candidates = (
                        [f"{self._url}/transcribe/base64"]
                        if path.endswith("/voice")
                        else [f"{self._url}/transcribe/base64", f"{self._url}/voice/transcribe/base64"]
                    )
                    resp = None
                    for target in candidates:
                        resp = await client.post(target, json=b64_payload)
                        if resp.status_code == 200:
                            return self._parse_transcription_body(resp.json(), language)
                        if resp.status_code != 404:
                            break
                    assert resp is not None
                    return TranscriptionResult(
                        success=False,
                        error=f"Service returned {resp.status_code}: {resp.text[:200]}",
                    )

                # 3. Legacy service (:8083 /api/v1/transcribe) with 404 fallthrough to awzeal & AitherVoice
                files = {"file": (filename, data_bytes)}
                form = {"language": language} if language else {}
                resp = await client.post(f"{self._url}/api/v1/transcribe", files=files, data=form)
                if resp.status_code == 200:
                    return self._parse_transcription_body(resp.json(), language)
                if resp.status_code == 404:
                    awz_payload = dict(b64_payload)
                    awz_payload["response_format"] = "verbose_json"
                    for target, body_obj in (
                        (f"{self._url}/v1/audio/transcriptions", awz_payload),
                        (f"{self._url}/transcribe/base64", b64_payload),
                        (f"{self._url}/voice/transcribe/base64", b64_payload),
                    ):
                        alt = await client.post(target, json=body_obj)
                        if alt.status_code == 200:
                            return self._parse_transcription_body(alt.json(), language)
                        if alt.status_code != 404:
                            resp = alt
                            break
            return TranscriptionResult(success=False, error=f"Service returned {resp.status_code}: {resp.text[:200]}")
        except httpx.ConnectError:
            return TranscriptionResult(success=False, error=f"Voice service unavailable at {self._url}")
        except Exception as exc:  # noqa: BLE001 - reported as result.error, never raised
            return TranscriptionResult(success=False, error=str(exc))

    async def synthesize(
        self,
        text: str,
        voice: str = _DEFAULT_VOICE,
        output_path: str | None = None,
        *,
        ear_qa: str | None = None,
        max_rerolls: int | None = None,
    ) -> SynthesisResult:
        if not text.strip():
            return SynthesisResult(success=False, error="Text must not be empty")
        policy = resolve_ear_qa_policy(ear_qa)
        payload: dict[str, Any] = {"text": text, "voice": voice}
        if policy != "off":
            payload["ear_qa"] = policy
            if max_rerolls is not None:
                payload["max_rerolls"] = int(max_rerolls)
        try:
            async with httpx.AsyncClient(timeout=_TIMEOUT_SECONDS) as client:
                resp = await client.post(f"{self._url}/api/v1/synthesize", json=payload)
            if resp.status_code == 200:
                content_type = resp.headers.get("content-type", "")
                ear_verdict: dict | None = None
                if "audio" in content_type or "octet-stream" in content_type:
                    audio_data = resp.content
                else:
                    body = resp.json()
                    audio_b64 = body.get("audio") or body.get("audio_base64") or ""
                    audio_data = base64.b64decode(audio_b64) if audio_b64 else b""
                    if isinstance(body.get("ear_verdict"), dict):
                        ear_verdict = body["ear_verdict"]
                return _finish_synthesis(audio_data, output_path, ear_verdict=ear_verdict)
            return SynthesisResult(success=False, error=f"Service returned {resp.status_code}: {resp.text[:200]}")
        except httpx.ConnectError:
            return SynthesisResult(success=False, error=f"Voice service unavailable at {self._url}")
        except Exception as exc:  # noqa: BLE001
            return SynthesisResult(success=False, error=str(exc))

    async def verify_audio(
        self, audio: str | bytes, expected_text: str, *, engine: str = ""
    ) -> dict:
        started = time.monotonic()
        try:
            data_bytes, filename = _read_audio(audio)
        except FileNotFoundError as exc:
            return {
                "passed": False,
                "measured": False,
                "failed_tokens": [],
                "heard_phones": "",
                "heard_text": "",
                "digit_mismatches": [],
                "latency_ms": 0.0,
                "repair_hint": "",
                "attempts": 1,
                "error": str(exc),
                "expected_text": expected_text,
            }
        payload = {
            "audio_base64": base64.b64encode(data_bytes).decode("ascii"),
            "expected_text": expected_text,
            "engine": engine or "",
            "filename": filename,
        }
        try:
            async with httpx.AsyncClient(timeout=_TIMEOUT_SECONDS) as client:
                resp = await client.post(f"{self._url}/phonemes/verify", json=payload)
            elapsed = round((time.monotonic() - started) * 1000.0, 2)
            if resp.status_code == 200:
                body = resp.json()
                if isinstance(body, dict):
                    body.setdefault("latency_ms", elapsed)
                    body.setdefault("expected_text", expected_text)
                    return body
            return {
                "passed": True,
                "measured": False,
                "failed_tokens": [],
                "heard_phones": "",
                "heard_text": "",
                "digit_mismatches": [],
                "latency_ms": elapsed,
                "repair_hint": "",
                "attempts": 1,
                "warnings": [f"ear_qa_http_{resp.status_code}: {resp.text[:200]}"],
                "expected_text": expected_text,
            }
        except Exception as exc:  # noqa: BLE001
            elapsed = round((time.monotonic() - started) * 1000.0, 2)
            return {
                "passed": True,
                "measured": False,
                "failed_tokens": [],
                "heard_phones": "",
                "heard_text": "",
                "digit_mismatches": [],
                "latency_ms": elapsed,
                "repair_hint": "",
                "attempts": 1,
                "warnings": [f"ear_qa_unavailable: {exc}"],
                "expected_text": expected_text,
            }

    async def analyze_emotion(self, audio: str | bytes) -> EmotionResult:
        try:
            data_bytes, filename = _read_audio(audio)
        except FileNotFoundError as exc:
            return EmotionResult(success=False, error=str(exc))
        try:
            async with httpx.AsyncClient(timeout=_TIMEOUT_SECONDS) as client:
                resp = await client.post(f"{self._url}/api/v1/emotion", files={"file": (filename, data_bytes)})
            if resp.status_code == 200:
                body = resp.json()
                return EmotionResult(
                    success=True,
                    emotion=body.get("emotion", "neutral"),
                    intensity=body.get("intensity", 0.0),
                    sensation=body.get("sensation", ""),
                )
            return EmotionResult(success=False, error=f"Service returned {resp.status_code}: {resp.text[:200]}")
        except httpx.ConnectError:
            return EmotionResult(success=False, error=f"Voice service unavailable at {self._url}")
        except Exception as exc:  # noqa: BLE001
            return EmotionResult(success=False, error=str(exc))

    async def status(self) -> dict:
        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                resp = await client.get(f"{self._url}/health")
            if resp.status_code == 200:
                return resp.json()
            return {"status": "error", "code": resp.status_code, "backend": self.name}
        except httpx.ConnectError:
            return {"status": "unavailable", "url": self._url, "backend": self.name}
        except Exception as exc:  # noqa: BLE001
            return {"status": "error", "error": str(exc), "backend": self.name}


# ─────────────────────────────────────────────────────────────────────────────
# Backend: OpenAI (Whisper STT + TTS)
# ─────────────────────────────────────────────────────────────────────────────

class OpenAIVoiceBackend(VoiceBackend):
    """OpenAI Whisper transcription + TTS. Requires the ``openai`` package."""

    name = "openai"

    def __init__(self, api_key: str = "", stt_model: str = "", tts_model: str = ""):
        try:
            from openai import AsyncOpenAI  # noqa: F401 - presence check
        except ImportError as exc:  # surfaced to the factory, which falls back
            raise ImportError("openai package not installed (pip install 'awdk[voice-cloud]')") from exc
        self._api_key = api_key or os.getenv("OPENAI_API_KEY", "")
        self._stt_model = stt_model or os.getenv("AITHER_VOICE_OPENAI_STT", "whisper-1")
        self._tts_model = tts_model or os.getenv("AITHER_VOICE_OPENAI_TTS", "tts-1")

    def _client(self):
        from openai import AsyncOpenAI
        return AsyncOpenAI(api_key=self._api_key) if self._api_key else AsyncOpenAI()

    async def transcribe(self, audio: str | bytes, language: str | None = None) -> TranscriptionResult:
        try:
            data_bytes, filename = _read_audio(audio)
        except FileNotFoundError as exc:
            return TranscriptionResult(success=False, error=str(exc))
        try:
            kwargs = {"model": self._stt_model, "file": (filename, data_bytes)}
            if language:
                kwargs["language"] = language
            resp = await self._client().audio.transcriptions.create(**kwargs)
            return TranscriptionResult(success=True, text=getattr(resp, "text", "") or "", language=language or "")
        except Exception as exc:  # noqa: BLE001
            return TranscriptionResult(success=False, error=str(exc))

    async def synthesize(
        self,
        text: str,
        voice: str = _DEFAULT_VOICE,
        output_path: str | None = None,
        *,
        ear_qa: str | None = None,
        max_rerolls: int | None = None,
    ) -> SynthesisResult:
        if not text.strip():
            return SynthesisResult(success=False, error="Text must not be empty")
        try:
            client = self._client()
            async with client.audio.speech.with_streaming_response.create(
                model=self._tts_model, voice=voice, input=text
            ) as response:
                audio_data = await response.read()
            return _finish_synthesis(audio_data, output_path)
        except Exception as exc:  # noqa: BLE001
            return SynthesisResult(success=False, error=str(exc))


# ─────────────────────────────────────────────────────────────────────────────
# Backend: Sarvam.ai (STT/TTS — strong on Indian languages)
# ─────────────────────────────────────────────────────────────────────────────

class SarvamVoiceBackend(VoiceBackend):
    """Sarvam.ai STT/TTS. Key from AITHER_SARVAM_API_KEY (or DAO_SARVAM_API_KEY)."""

    name = "sarvam"
    _BASE = "https://api.sarvam.ai"

    def __init__(self, api_key: str = "", language: str = ""):
        self._key = api_key or os.getenv("AITHER_SARVAM_API_KEY", "") or os.getenv("DAO_SARVAM_API_KEY", "")
        self._lang = language or os.getenv("AITHER_SARVAM_LANGUAGE", "") or os.getenv("DAO_SARVAM_LANGUAGE", "en-IN")

    async def transcribe(self, audio: str | bytes, language: str | None = None) -> TranscriptionResult:
        if not self._key:
            return TranscriptionResult(success=False, error="Sarvam not configured (AITHER_SARVAM_API_KEY)")
        try:
            data_bytes, filename = _read_audio(audio)
        except FileNotFoundError as exc:
            return TranscriptionResult(success=False, error=str(exc))
        try:
            fmt = (filename.rsplit(".", 1)[-1] if "." in filename else "wav").lower()
            async with httpx.AsyncClient(timeout=60.0) as c:
                r = await c.post(
                    f"{self._BASE}/speech-to-text",
                    headers={"api-subscription-key": self._key},
                    files={"file": (filename, data_bytes, f"audio/{fmt}")},
                    data={"language_code": language or self._lang},
                )
            if r.status_code == 200:
                return TranscriptionResult(success=True, text=r.json().get("transcript", ""), language=language or self._lang)
            return TranscriptionResult(success=False, error=f"Sarvam returned {r.status_code}: {r.text[:200]}")
        except Exception as exc:  # noqa: BLE001
            return TranscriptionResult(success=False, error=str(exc))

    async def synthesize(
        self,
        text: str,
        voice: str = _DEFAULT_VOICE,
        output_path: str | None = None,
        *,
        ear_qa: str | None = None,
        max_rerolls: int | None = None,
    ) -> SynthesisResult:
        if not text.strip():
            return SynthesisResult(success=False, error="Text must not be empty")
        if not self._key:
            return SynthesisResult(success=False, error="Sarvam not configured (AITHER_SARVAM_API_KEY)")
        try:
            async with httpx.AsyncClient(timeout=60.0) as c:
                r = await c.post(
                    f"{self._BASE}/text-to-speech",
                    headers={"api-subscription-key": self._key},
                    json={"inputs": [text[:1000]], "target_language_code": self._lang},
                )
            if r.status_code == 200:
                audios = r.json().get("audios") or []
                audio_data = base64.b64decode(audios[0]) if audios else b""
                return _finish_synthesis(audio_data, output_path)
            return SynthesisResult(success=False, error=f"Sarvam returned {r.status_code}: {r.text[:200]}")
        except Exception as exc:  # noqa: BLE001
            return SynthesisResult(success=False, error=str(exc))


# ─────────────────────────────────────────────────────────────────────────────
# Backend: Local offline (faster-whisper STT + Piper TTS)
# ─────────────────────────────────────────────────────────────────────────────

class LocalVoiceBackend(VoiceBackend):
    """Fully-offline STT via faster-whisper; TTS via Piper. Requires voice-local."""

    name = "local"

    def __init__(self, model_size: str = "", device: str = "", piper_model: str = ""):
        try:
            import faster_whisper  # noqa: F401 - presence check
        except ImportError as exc:
            raise ImportError("faster-whisper not installed (pip install 'awdk[voice-local]')") from exc
        self._model_size = model_size or os.getenv("AITHER_WHISPER_MODEL", "base")
        self._device = device or os.getenv("AITHER_WHISPER_DEVICE", "cpu")
        self._compute = os.getenv("AITHER_WHISPER_COMPUTE", "int8")
        self._piper_model = piper_model or os.getenv("AITHER_PIPER_MODEL", "")
        self._whisper = None

    def _get_whisper(self):
        if self._whisper is None:
            from faster_whisper import WhisperModel
            self._whisper = WhisperModel(self._model_size, device=self._device, compute_type=self._compute)
        return self._whisper

    async def transcribe(self, audio: str | bytes, language: str | None = None) -> TranscriptionResult:
        try:
            data_bytes, filename = _read_audio(audio)
        except FileNotFoundError as exc:
            return TranscriptionResult(success=False, error=str(exc))

        def _run() -> TranscriptionResult:
            import io
            model = self._get_whisper()
            source = io.BytesIO(data_bytes)
            segments, info = model.transcribe(source, language=language)
            text = " ".join(seg.text.strip() for seg in segments).strip()
            return TranscriptionResult(
                success=True,
                text=text,
                language=getattr(info, "language", language or ""),
                duration_seconds=float(getattr(info, "duration", 0.0) or 0.0),
            )

        try:
            return await asyncio.to_thread(_run)
        except Exception as exc:  # noqa: BLE001
            return TranscriptionResult(success=False, error=str(exc))

    async def synthesize(
        self,
        text: str,
        voice: str = _DEFAULT_VOICE,
        output_path: str | None = None,
        *,
        ear_qa: str | None = None,
        max_rerolls: int | None = None,
    ) -> SynthesisResult:
        if not text.strip():
            return SynthesisResult(success=False, error="Text must not be empty")
        if not self._piper_model:
            return SynthesisResult(success=False, error="Piper TTS not configured (set AITHER_PIPER_MODEL to a .onnx voice)")

        def _run() -> bytes:
            import io
            import wave
            from piper import PiperVoice
            voice_model = PiperVoice.load(self._piper_model)
            buf = io.BytesIO()
            with wave.open(buf, "wb") as wav:
                # piper-tts >= 1.3 renamed the wave-writing call to synthesize_wav;
                # its synthesize() now yields audio chunks and never sets the wave
                # header ("# channels not specified"). Older releases only have
                # synthesize(text, wav_file).
                if hasattr(voice_model, "synthesize_wav"):
                    voice_model.synthesize_wav(text, wav)
                else:
                    voice_model.synthesize(text, wav)
            return buf.getvalue()

        try:
            audio_data = await asyncio.to_thread(_run)
            return _finish_synthesis(audio_data, output_path)
        except ImportError as exc:
            return SynthesisResult(success=False, error=f"piper-tts not installed: {exc}")
        except Exception as exc:  # noqa: BLE001
            return SynthesisResult(success=False, error=str(exc))


# ─────────────────────────────────────────────────────────────────────────────
# Backend: Mock (deterministic, no network/models) — for tests & demos
# ─────────────────────────────────────────────────────────────────────────────

class MockVoiceBackend(VoiceBackend):
    """Deterministic stub. Transcript = filename stem; audio = UTF-8 marker bytes."""

    name = "mock"

    async def transcribe(self, audio: str | bytes, language: str | None = None) -> TranscriptionResult:
        if isinstance(audio, (bytes, bytearray)):
            return TranscriptionResult(success=True, text="mock audio", language=language or "en")
        stem = Path(audio).stem.replace("test_", "").replace("_", " ")
        return TranscriptionResult(success=True, text=stem or "mock audio", language=language or "en")

    async def synthesize(
        self,
        text: str,
        voice: str = _DEFAULT_VOICE,
        output_path: str | None = None,
        *,
        ear_qa: str | None = None,
        max_rerolls: int | None = None,
    ) -> SynthesisResult:
        audio_data = f"[MOCK AUDIO: {text[:50]}...]".encode("utf-8")
        policy = resolve_ear_qa_policy(ear_qa)
        verdict: dict | None = None
        if policy != "off":
            verdict = {
                "passed": True,
                "measured": True,
                "mode": policy,
                "attempts": 1,
                "failed_tokens": [],
                "heard_phones": "",
                "heard_text": text,
                "digit_mismatches": [],
                "latency_ms": 0.0,
                "repair_hint": "",
                "expected_text": text,
            }
        return _finish_synthesis(audio_data, output_path, ear_verdict=verdict)

    async def verify_audio(
        self, audio: str | bytes, expected_text: str, *, engine: str = ""
    ) -> dict:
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

    async def analyze_emotion(self, audio: str | bytes) -> EmotionResult:
        return EmotionResult(success=True, emotion="neutral", intensity=0.5, sensation="calm")


def _finish_synthesis(
    audio_data: bytes,
    output_path: str | None,
    *,
    ear_verdict: dict | None = None,
) -> SynthesisResult:
    """Shared tail for synthesize(): optionally write to disk, return result."""
    saved_path = ""
    if output_path and audio_data:
        out = Path(output_path)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(audio_data)
        saved_path = str(out)
    return SynthesisResult(
        success=bool(audio_data),
        audio_path=saved_path,
        audio_data=audio_data,
        error="" if audio_data else "empty audio",
        ear_verdict=ear_verdict,
    )


# ─────────────────────────────────────────────────────────────────────────────
# Backend factory
# ─────────────────────────────────────────────────────────────────────────────

_BACKENDS = {
    "service": ServiceVoiceBackend,
    "openai": OpenAIVoiceBackend,
    "sarvam": SarvamVoiceBackend,
    "local": LocalVoiceBackend,
    "mock": MockVoiceBackend,
}

_backend_singleton: VoiceBackend | None = None
_backend_singleton_kind: str = ""


def _resolve_auto() -> str:
    """Pick a backend when AITHER_VOICE_BACKEND=auto."""
    if os.getenv("AITHER_VOICE_URL"):
        return "service"
    if os.getenv("OPENAI_API_KEY"):
        return "openai"
    try:
        import faster_whisper  # noqa: F401
        return "local"
    except ImportError:
        return "service"


def get_voice_backend(kind: str | None = None) -> VoiceBackend:
    """Return a voice backend (cached singleton for the env-selected default).

    Args:
        kind: explicit backend name; defaults to ``AITHER_VOICE_BACKEND`` ("service").
              ``"auto"`` probes the environment. Unknown / unavailable backends fall
              back to the service backend (never raises).
    """
    global _backend_singleton, _backend_singleton_kind
    desired = (kind or os.getenv("AITHER_VOICE_BACKEND", "service")).lower().strip()
    if desired == "auto":
        desired = _resolve_auto()

    if kind is None and _backend_singleton is not None and _backend_singleton_kind == desired:
        return _backend_singleton

    backend = _construct_backend(desired)

    if kind is None:
        _backend_singleton = backend
        _backend_singleton_kind = desired
    return backend


def _construct_backend(kind: str) -> VoiceBackend:
    cls = _BACKENDS.get(kind)
    if cls is None:
        logger.warning("Unknown voice backend %r; falling back to 'service'", kind)
        return ServiceVoiceBackend()
    try:
        return cls()
    except ImportError as exc:
        logger.warning("Voice backend %r unavailable (%s); falling back to 'service'", kind, exc)
        return ServiceVoiceBackend()


def reset_voice_backend() -> None:
    """Drop the cached backend singleton (test isolation when env changes)."""
    global _backend_singleton, _backend_singleton_kind
    _backend_singleton = None
    _backend_singleton_kind = ""


# ─────────────────────────────────────────────────────────────────────────────
# VoiceClient — stable facade over a backend
# ─────────────────────────────────────────────────────────────────────────────

class VoiceClient:
    """Async client for STT/TTS/emotion. Delegates to a pluggable backend.

    Args:
        service_url: if set, pins the ``service`` backend to this URL (back-compat).
        backend: explicit backend name; otherwise ``AITHER_VOICE_BACKEND``.
    """

    def __init__(
        self,
        service_url: str = "",
        backend: str = "",
        *,
        ear_qa: str | None = None,
        ear_verifier: Optional[Callable[..., Any]] = None,
    ):
        if service_url:
            self._backend: VoiceBackend = ServiceVoiceBackend(service_url)
        else:
            self._backend = get_voice_backend(backend or None)
        # Back-compat attribute some callers introspect for logging.
        self._url = getattr(self._backend, "_url", "")
        self._service_url = self._url
        self._ear_qa = ear_qa
        self._ear_verifier = ear_verifier

    @property
    def backend_name(self) -> str:
        return self._backend.name

    async def transcribe(self, audio_path: str | bytes, language: str | None = None) -> TranscriptionResult:
        return await self._backend.transcribe(audio_path, language)

    async def _call_backend_synthesize(
        self,
        text: str,
        *,
        voice: str,
        output_path: str | None,
        ear_qa: str | None = None,
        max_rerolls: int | None = None,
    ) -> SynthesisResult:
        import inspect

        fn = self._backend.synthesize
        kwargs: dict[str, Any] = {"voice": voice, "output_path": output_path}
        try:
            params = inspect.signature(fn).parameters
            accepts_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
            if accepts_var_kw or "ear_qa" in params:
                kwargs["ear_qa"] = ear_qa
            if accepts_var_kw or "max_rerolls" in params:
                kwargs["max_rerolls"] = max_rerolls
        except (TypeError, ValueError):
            pass
        return await fn(text, **kwargs)

    async def synthesize(
        self,
        text: str,
        voice: str = _DEFAULT_VOICE,
        output_path: str | None = None,
        *,
        ear_qa: str | None = None,
        max_rerolls: int | None = None,
    ) -> SynthesisResult:
        # "custom:<name>" = a voice built for this workspace on Genesis, whatever the
        # backend -- except the offline mock backend, which must never touch the network.
        from adk.custom_voices import is_custom, synthesize_custom

        policy = resolve_ear_qa_policy(ear_qa if ear_qa is not None else self._ear_qa)
        if self._ear_verifier is not None and policy != "off":
            attempts_total = (1 + max(0, int(max_rerolls if max_rerolls is not None else 2))) if policy == "gate_reroll" else 1
            best_result: SynthesisResult | None = None
            for attempt in range(1, attempts_total + 1):
                if is_custom(voice) and self._backend.name != "mock":
                    res = await synthesize_custom(text, voice, output_path=output_path)
                else:
                    res = await self._call_backend_synthesize(
                        text,
                        voice=voice,
                        output_path=output_path,
                        ear_qa="off",
                    )
                if not res.success:
                    return res
                verdict = await self._invoke_ear_verifier(
                    res.audio_data or res.audio_path,
                    text,
                    engine=voice,
                )
                verdict["mode"] = policy
                verdict["attempts"] = attempt
                res.ear_verdict = verdict
                best_result = res
                if verdict.get("passed", True) or not verdict.get("measured", True):
                    return res
            assert best_result is not None
            return best_result

        if is_custom(voice) and self._backend.name != "mock":
            result = await synthesize_custom(text, voice, output_path=output_path)
        else:
            result = await self._call_backend_synthesize(
                text,
                voice=voice,
                output_path=output_path,
                ear_qa=policy,
                max_rerolls=max_rerolls,
            )
        return result

    async def verify_audio(
        self,
        audio_path: str | bytes,
        expected_text: str,
        *,
        engine: str = "",
    ) -> dict:
        """Run Ear QA verification of ``audio_path`` (path or bytes) against ``expected_text``."""
        if self._ear_verifier is not None:
            return await self._invoke_ear_verifier(audio_path, expected_text, engine=engine)
        return await self._backend.verify_audio(audio_path, expected_text, engine=engine)

    async def _invoke_ear_verifier(
        self,
        audio: str | bytes,
        expected_text: str,
        *,
        engine: str = "",
    ) -> dict:
        verifier = self._ear_verifier
        assert verifier is not None
        fn = getattr(verifier, "verify", verifier)
        if isinstance(audio, (bytes, bytearray)):
            audio_bytes, filename = bytes(audio), "utterance.wav"
        else:
            audio_bytes, filename = _read_audio(audio)
        try:
            raw = fn(audio_bytes, expected_text, engine=engine, filename=filename)
        except TypeError:
            raw = fn(audio_bytes, expected_text)
        if inspect.isawaitable(raw):
            raw = await raw
        if hasattr(raw, "to_dict"):
            return raw.to_dict()
        if isinstance(raw, dict):
            return dict(raw)
        return {
            "passed": bool(raw),
            "measured": True,
            "failed_tokens": [],
            "heard_phones": "",
            "heard_text": "",
            "digit_mismatches": [],
            "latency_ms": 0.0,
            "repair_hint": "",
            "attempts": 1,
            "expected_text": expected_text,
        }

    async def analyze_emotion(self, audio_path: str | bytes) -> EmotionResult:
        return await self._backend.analyze_emotion(audio_path)

    async def status(self) -> dict:
        return await self._backend.status()

    def available_voices(self) -> list[dict]:
        return self._backend.available_voices()


# ─────────────────────────────────────────────────────────────────────────────
# Convenience functions
# ─────────────────────────────────────────────────────────────────────────────

async def hear(path: str | bytes) -> str:
    """Transcribe audio to text. Returns empty string on failure."""
    result = await get_voice_client().transcribe(path)
    return result.text if result.success else ""


async def say(text: str, voice: str = _DEFAULT_VOICE) -> bytes:
    """Synthesize text to audio bytes. Returns empty bytes on failure."""
    result = await get_voice_client().synthesize(text, voice=voice)
    return result.audio_data if result.success else b""


async def feel(path: str | bytes) -> str:
    """Detect emotion from audio. Returns emotion string or empty on failure."""
    result = await get_voice_client().analyze_emotion(path)
    return result.emotion if result.success else ""


# ─────────────────────────────────────────────────────────────────────────────
# Module singleton
# ─────────────────────────────────────────────────────────────────────────────

_instance: VoiceClient | None = None


def get_voice_client(service_url: str | None = None) -> VoiceClient:
    """Get or create the module-level VoiceClient singleton."""
    global _instance
    if _instance is None or service_url:
        _instance = VoiceClient(service_url=service_url or "")
    return _instance
