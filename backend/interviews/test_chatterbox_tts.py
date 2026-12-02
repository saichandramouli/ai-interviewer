import pytest
import io
import wave
import struct
from unittest.mock import MagicMock, patch

from integrations.speech.factory import SpeechProviderFactory
from integrations.speech.tts.mock import MockTTSProvider
from integrations.speech.tts.elevenlabs import ElevenLabsTTSProvider
from integrations.speech.tts.chatterbox import (
    NVIDIAChatterboxTTSProvider,
    split_text_into_sentences,
    concatenate_wav_buffers,
)
from integrations.speech.base import (
    TTSError,
    ProviderTimeoutError,
    ProviderRateLimitError,
    AudioValidationError,
)
from interviews.services.audio_converter import wav_to_pcm16le_48k, chunk_pcm16_audio


def make_dummy_wav(num_samples: int = 4800, sample_rate: int = 48000) -> bytes:
    """Creates a valid in-memory WAV byte stream for testing."""
    buf = io.BytesIO()
    with wave.open(buf, 'wb') as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        # 16-bit sine-like samples
        data = struct.pack(f"<{num_samples}h", *([1000] * num_samples))
        wf.writeframes(data)
    return buf.getvalue()


class TestNVIDIAChatterboxTTSProvider:

    def test_factory_provider_selection(self, monkeypatch):
        monkeypatch.setenv("TTS_PROVIDER", "mock")
        provider = SpeechProviderFactory.get_tts_provider()
        assert isinstance(provider, MockTTSProvider)

        monkeypatch.setenv("TTS_PROVIDER", "elevenlabs")
        provider = SpeechProviderFactory.get_tts_provider()
        assert isinstance(provider, ElevenLabsTTSProvider)

        monkeypatch.setenv("TTS_PROVIDER", "nvidia_chatterbox")
        provider = SpeechProviderFactory.get_tts_provider()
        assert isinstance(provider, NVIDIAChatterboxTTSProvider)

        monkeypatch.setenv("TTS_PROVIDER", "chatterbox")
        provider = SpeechProviderFactory.get_tts_provider()
        assert isinstance(provider, NVIDIAChatterboxTTSProvider)

    def test_provider_initialization_defaults(self):
        provider = NVIDIAChatterboxTTSProvider(api_key="test_key_123")
        assert provider.server == "grpc.nvcf.nvidia.com:443"
        assert provider.function_id == "ddacc747-1269-4fab-bfd9-8f593dead106"
        assert provider.default_voice == "Chatterbox-Multilingual.en-US.Male"
        assert provider.default_language == "en-US"
        assert provider.timeout == 25.0
        assert provider.api_key == "test_key_123"

    def test_empty_text_validation_fails(self):
        provider = NVIDIAChatterboxTTSProvider(api_key="test_key")
        with pytest.raises(AudioValidationError):
            provider.synthesize("   ")

    def test_missing_api_key_raises_error(self, monkeypatch):
        monkeypatch.delenv("NVIDIA_API_KEY", raising=False)
        provider = NVIDIAChatterboxTTSProvider(api_key="")
        with pytest.raises(TTSError) as exc_info:
            provider.synthesize("Hello candidate.")
        assert exc_info.value.error_code == "TTS_AUTH_MISSING"

    def test_text_splitting_sentence_boundaries(self):
        # Short sentence: no split
        short_text = "Can you describe your experience with microservices?"
        chunks = split_text_into_sentences(short_text, max_chars=100)
        assert chunks == [short_text]

        # Multi-sentence splitting at sentence boundaries
        long_text = (
            "Welcome to the technical interview. Today we will assess Python and distributed systems. "
            "First, tell me about your background. Then we will move on to concurrency."
        )
        chunks = split_text_into_sentences(long_text, max_chars=90)
        assert len(chunks) > 1
        for chunk in chunks:
            assert len(chunk) <= 90
            assert not chunk.endswith("  ")

    def test_audio_concatenation(self):
        wav1 = make_dummy_wav(4800, sample_rate=48000)
        wav2 = make_dummy_wav(2400, sample_rate=48000)

        combined = concatenate_wav_buffers([wav1, wav2])
        assert len(combined) > len(wav1)

        # Verify combined is a readable valid WAV file
        with wave.open(io.BytesIO(combined), 'rb') as wf:
            assert wf.getframerate() == 48000
            assert wf.getnframes() == 7200  # 4800 + 2400

    @patch("integrations.speech.tts.chatterbox.NVIDIAChatterboxTTSProvider._get_grpc_client")
    def test_successful_synthesis(self, mock_client_getter):
        dummy_wav = make_dummy_wav(4800)
        mock_response = MagicMock(audio=dummy_wav)
        mock_client = MagicMock()
        mock_client.synthesize.return_value = mock_response
        mock_rcl = MagicMock()
        mock_client_getter.return_value = (mock_rcl, mock_client)

        provider = NVIDIAChatterboxTTSProvider(api_key="nvapi_test_key")
        result = provider.synthesize(
            text="Welcome to People-Prime. Let us begin our technical assessment.",
            language="en-US"
        )

        assert result is not None
        assert result.provider_name == "nvidia_chatterbox"
        assert result.audio_bytes is not None
        assert result.sample_rate == 48000
        assert mock_client.synthesize.called

    @patch("integrations.speech.tts.chatterbox.NVIDIAChatterboxTTSProvider._get_grpc_client")
    def test_empty_audio_response_raises_error(self, mock_client_getter):
        mock_response = MagicMock(audio=b"")
        mock_client = MagicMock()
        mock_client.synthesize.return_value = mock_response
        mock_client_getter.return_value = (MagicMock(), mock_client)

        provider = NVIDIAChatterboxTTSProvider(api_key="nvapi_test_key")
        with pytest.raises(TTSError) as exc_info:
            provider.synthesize("Test prompt")
        assert exc_info.value.error_code == "TTS_EMPTY_AUDIO"

    @patch("integrations.speech.tts.chatterbox.NVIDIAChatterboxTTSProvider._get_grpc_client")
    def test_authentication_error_handling(self, mock_client_getter):
        mock_client = MagicMock()
        mock_err = Exception("401 UNAUTHENTICATED: Invalid API token")
        mock_client.synthesize.side_effect = mock_err
        mock_client_getter.return_value = (MagicMock(), mock_client)

        provider = NVIDIAChatterboxTTSProvider(api_key="bad_token")
        with pytest.raises(TTSError) as exc_info:
            provider.synthesize("Test prompt")
        assert exc_info.value.error_code == "TTS_AUTH_FAILED"

    @patch("integrations.speech.tts.chatterbox.NVIDIAChatterboxTTSProvider._get_grpc_client")
    def test_entitlement_denied_error_handling(self, mock_client_getter):
        mock_client = MagicMock()
        mock_err = Exception("403 PERMISSION_DENIED: Function access not entitled")
        mock_client.synthesize.side_effect = mock_err
        mock_client_getter.return_value = (MagicMock(), mock_client)

        provider = NVIDIAChatterboxTTSProvider(api_key="nvapi_key")
        with pytest.raises(TTSError) as exc_info:
            provider.synthesize("Test prompt")
        assert exc_info.value.error_code == "TTS_ENTITLEMENT_DENIED"

    @patch("integrations.speech.tts.chatterbox.NVIDIAChatterboxTTSProvider._get_grpc_client")
    def test_timeout_error_handling(self, mock_client_getter):
        mock_client = MagicMock()
        mock_err = Exception("DEADLINE_EXCEEDED: synthesis timed out after 25s")
        mock_client.synthesize.side_effect = mock_err
        mock_client_getter.return_value = (MagicMock(), mock_client)

        provider = NVIDIAChatterboxTTSProvider(api_key="nvapi_key")
        with pytest.raises(ProviderTimeoutError) as exc_info:
            provider.synthesize("Test prompt")
        assert exc_info.value.error_code == "TTS_TIMEOUT"

    @patch("integrations.speech.tts.chatterbox.NVIDIAChatterboxTTSProvider._get_grpc_client")
    def test_audio_converter_compatibility(self, mock_client_getter):
        dummy_wav = make_dummy_wav(96000, sample_rate=48000)  # 2 seconds
        mock_response = MagicMock(audio=dummy_wav)
        mock_client = MagicMock()
        mock_client.synthesize.return_value = mock_response
        mock_client_getter.return_value = (MagicMock(), mock_client)

        provider = NVIDIAChatterboxTTSProvider(api_key="nvapi_test_key")
        result = provider.synthesize("Tell me about yourself.")

        # Ensure audio passes smoothly through our pipeline's audio converter
        pcm16_le = wav_to_pcm16le_48k(result.audio_bytes)
        assert len(pcm16_le) > 0
        assert len(pcm16_le) % 2 == 0  # 16-bit aligned

        chunks = chunk_pcm16_audio(pcm16_le, chunk_duration_ms=250)
        assert len(chunks) == 8  # 2000ms / 250ms = 8 chunks
        assert len(chunks[0]) == 24000  # 24,000 bytes per 250ms chunk
