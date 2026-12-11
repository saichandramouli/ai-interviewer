import os
from typing import Optional
from django.conf import settings

from integrations.speech.base import STTError
from integrations.speech.stt.base import BaseSTTProvider
from integrations.speech.stt.mock import MockSTTProvider
from integrations.speech.stt.deepgram import DeepgramSTTProvider
from integrations.speech.tts.base import BaseTTSProvider
from integrations.speech.tts.mock import MockTTSProvider
from integrations.speech.tts.elevenlabs import ElevenLabsTTSProvider


class SpeechProviderFactory:
    """
    Central factory for instantiating configured STT and TTS providers.
    Rejects unknown provider names and blocks mock providers outside DEBUG mode
    unless explicitly requested by tests.
    """

    @classmethod
    def _resolve_provider_name(cls, provider_type: Optional[str], env_key: str) -> tuple[str, bool]:
        explicit = provider_type is not None
        raw = provider_type if explicit else os.getenv(env_key, getattr(settings, env_key, "mock"))
        return (raw or "").lower().strip(), explicit

    @classmethod
    def _mock_allowed(cls, explicit: bool) -> bool:
        if explicit:
            return True
        if os.getenv("PYTEST_CURRENT_TEST"):
            return True
        return bool(getattr(settings, "ALLOW_MOCK_SPEECH_PROVIDERS", getattr(settings, "DEBUG", False)))

    @classmethod
    def get_stt_provider(cls, provider_type: Optional[str] = None) -> BaseSTTProvider:
        p_type, explicit = cls._resolve_provider_name(provider_type, "STT_PROVIDER")
        if p_type == "deepgram":
            provider = DeepgramSTTProvider()
            if not provider.api_key:
                raise STTError(
                    "STT_PROVIDER='deepgram' requires DEEPGRAM_API_KEY (or STT_API_KEY) to be configured.",
                    error_code="STT_AUTH_MISSING",
                )
            return provider
        if p_type == "mock":
            if not cls._mock_allowed(explicit):
                raise ValueError("STT_PROVIDER='mock' is not permitted when DEBUG is False.")
            return MockSTTProvider()
        raise ValueError(f"Unsupported STT provider configured: '{p_type}'")

    @classmethod
    def get_tts_provider(cls, provider_type: Optional[str] = None) -> BaseTTSProvider:
        p_type, explicit = cls._resolve_provider_name(provider_type, "TTS_PROVIDER")
        if p_type == "elevenlabs":
            return ElevenLabsTTSProvider()
        if p_type in ("nvidia_chatterbox", "chatterbox", "nvidia"):
            from integrations.speech.tts.chatterbox import NVIDIAChatterboxTTSProvider
            return NVIDIAChatterboxTTSProvider()
        if p_type == "mock":
            if not cls._mock_allowed(explicit):
                raise ValueError("TTS_PROVIDER='mock' is not permitted when DEBUG is False.")
            return MockTTSProvider()
        raise ValueError(f"Unsupported TTS provider configured: '{p_type}'")
