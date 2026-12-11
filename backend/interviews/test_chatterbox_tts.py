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
        mock_future = MagicMock()
        mock_future.result.return_value = mock_response
        mock_client = MagicMock()
        mock_client.synthesize.return_value = mock_future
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
        assert mock_client.synthesize.call_args.kwargs["future"] is True
        mock_future.result.assert_called_once()
        mock_future.cancel.assert_not_called()

    @patch("integrations.speech.tts.chatterbox.NVIDIAChatterboxTTSProvider._get_grpc_client")
    def test_empty_audio_response_raises_error(self, mock_client_getter):
        mock_response = MagicMock(audio=b"")
        mock_future = MagicMock()
        mock_future.result.return_value = mock_response
        mock_client = MagicMock()
        mock_client.synthesize.return_value = mock_future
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
        mock_future = MagicMock()
        mock_future.result.return_value = mock_response
        mock_client = MagicMock()
        mock_client.synthesize.return_value = mock_future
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

    @patch("integrations.speech.tts.chatterbox.NVIDIAChatterboxTTSProvider._get_grpc_client")
    def test_grpc_future_timeout_triggers_cancel_and_handles_cancel_failure(self, mock_client_getter):
        import grpc

        # 1. Timeout triggers cancel() -> returns True
        mock_future = MagicMock()
        mock_future.result.side_effect = grpc.FutureTimeoutError()
        mock_future.cancel.return_value = True
        mock_client = MagicMock()
        mock_client.synthesize.return_value = mock_future
        mock_client_getter.return_value = (MagicMock(), mock_client)

        provider = NVIDIAChatterboxTTSProvider(api_key="nvapi_key", timeout=25.0)
        with pytest.raises(ProviderTimeoutError) as exc_info:
            provider.synthesize("Test timeout cancellation.")
        assert exc_info.value.error_code == "TTS_TIMEOUT"
        assert mock_client.synthesize.call_args.kwargs["future"] is True
        mock_future.cancel.assert_called_once()

        # 2. cancel() returns False -> still raises TTS_TIMEOUT cleanly
        mock_future_false = MagicMock()
        mock_future_false.result.side_effect = grpc.FutureTimeoutError()
        mock_future_false.cancel.return_value = False
        mock_client.synthesize.return_value = mock_future_false
        with pytest.raises(ProviderTimeoutError) as exc_false:
            provider.synthesize("Test cancel false.")
        assert exc_false.value.error_code == "TTS_TIMEOUT"
        mock_future_false.cancel.assert_called_once()

        # 3. cancel() raises RuntimeError -> does not mask TTS_TIMEOUT
        mock_future_err = MagicMock()
        mock_future_err.result.side_effect = grpc.FutureTimeoutError()
        mock_future_err.cancel.side_effect = RuntimeError("cancel boom")
        mock_client.synthesize.return_value = mock_future_err
        with pytest.raises(ProviderTimeoutError) as exc_err:
            provider.synthesize("Test cancel exception.")
        assert exc_err.value.error_code == "TTS_TIMEOUT"

    @patch("integrations.speech.tts.chatterbox.NVIDIAChatterboxTTSProvider._get_grpc_client")
    def test_overall_deadline_across_segments_prevents_starting_segment_after_expiry(self, mock_client_getter):
        dummy_wav = make_dummy_wav(4800)
        mock_future = MagicMock()
        mock_future.result.return_value = MagicMock(audio=dummy_wav)
        mock_client = MagicMock()
        mock_client.synthesize.return_value = mock_future
        mock_client_getter.return_value = (MagicMock(), mock_client)

        # Two long sentences -> 2 segments
        long_text = ("A" * 300 + ". ") + ("B" * 300 + ".")
        provider = NVIDIAChatterboxTTSProvider(api_key="nvapi_key", timeout=25.0)

        # Simulate monotonic clock: start=100.0 (deadline=125.0), seg1 check=100.0 (rem=25.0),
        # seg1_call=100.0, seg2 check=126.0 (past deadline -> no 2nd RPC!)
        with patch("integrations.speech.tts.chatterbox.time.monotonic", side_effect=[100.0, 100.0, 126.0]):
            with pytest.raises(ProviderTimeoutError) as exc_info:
                provider.synthesize(long_text)
        assert exc_info.value.error_code == "TTS_TIMEOUT"
        assert mock_client.synthesize.call_count == 1  # Segment 2 RPC never started!

    @patch("integrations.speech.tts.chatterbox.NVIDIAChatterboxTTSProvider._get_grpc_client")
    def test_rate_limit_connection_failure_malformed_audio_and_partial_segment_failure(self, mock_client_getter):
        from integrations.speech.base import AudioValidationError, ProviderRateLimitError

        mock_client = MagicMock()
        mock_client_getter.return_value = (MagicMock(), mock_client)
        provider = NVIDIAChatterboxTTSProvider(api_key="nvapi_key", timeout=25.0)

        # 1. Rate-limit error
        mock_future_rl = MagicMock()
        mock_future_rl.result.side_effect = Exception("429 RESOURCE_EXHAUSTED: Rate limit")
        mock_client.synthesize.return_value = mock_future_rl
        with pytest.raises(ProviderRateLimitError) as rl_exc:
            provider.synthesize("Rate limit test")
        assert rl_exc.value.error_code == "TTS_RATE_LIMIT"

        # 2. Connection failure
        mock_future_conn = MagicMock()
        mock_future_conn.result.side_effect = Exception("UNAVAILABLE: DNS resolution failed")
        mock_client.synthesize.return_value = mock_future_conn
        with pytest.raises(TTSError) as conn_exc:
            provider.synthesize("Connection failure test")
        assert conn_exc.value.error_code == "TTS_PROVIDER_ERROR"

        # 3. Malformed WAV header
        mock_future_bad_wav = MagicMock()
        mock_future_bad_wav.result.return_value = MagicMock(audio=b"RIFF\x00\x00badwav")
        mock_client.synthesize.return_value = mock_future_bad_wav
        with pytest.raises(AudioValidationError) as bad_wav_exc:
            provider.synthesize("Malformed WAV test")
        assert bad_wav_exc.value.error_code == "TTS_MALFORMED_AUDIO"

        # 4. Unaligned 16-bit PCM bytes
        mock_future_odd_pcm = MagicMock()
        mock_future_odd_pcm.result.return_value = MagicMock(audio=b"\x01\x02\x03")
        mock_client.synthesize.return_value = mock_future_odd_pcm
        with pytest.raises(AudioValidationError) as odd_exc:
            provider.synthesize("Odd PCM test")
        assert odd_exc.value.error_code == "TTS_MALFORMED_AUDIO"

        # 5. Partial multi-segment failure -> raises without returning partial audio
        ok_future = MagicMock()
        ok_future.result.return_value = MagicMock(audio=make_dummy_wav(4800))
        fail_future = MagicMock()
        fail_future.result.side_effect = Exception("UNAVAILABLE: stream broken")
        mock_client.synthesize.side_effect = [ok_future, fail_future]
        long_text = ("A" * 300 + ". ") + ("B" * 300 + ".")
        with pytest.raises(TTSError):
            provider.synthesize(long_text)


@pytest.mark.django_db
def test_process_candidate_turn_chatterbox_timeout_cleanup_and_next_turn_recovery():
    import grpc
    from django.contrib.auth import get_user_model
    from django.utils import timezone
    from candidates.models import Candidate
    from interviews.models import Interview, InterviewEvent, InterviewQuestion, TranscriptEntry
    from interviews.services.dialogue_service import DialogueTurnResponse
    from interviews.services.meetstream_service import TranscriptProcessingService
    from interviews.services.turn_lock import InterviewTurnLock
    from jobs.models import Job

    User = get_user_model()
    recruiter = User.objects.create_user(email="rec_cb_to@example.com", password="TestPassword123!")
    candidate = Candidate.objects.create(
        full_name="Chatterbox Timeout Candidate",
        email="cand_cb_to@example.com",
        consent_status=Candidate.CONSENT_GRANTED,
        consent_recorded_at=timezone.now(),
        created_by=recruiter,
    )
    job = Job.objects.create(title="Backend Engineer", description="Python", created_by=recruiter)
    interview = Interview.objects.create(
        candidate=candidate,
        job=job,
        created_by=recruiter,
        status=Interview.STATUS_IN_PROGRESS,
        bot_status="in_call",
        meetstream_bot_id="bot_cb_to_1",
        is_ai_speaking=False,
        plan_data={"introduction": "Hi", "closing_statement": "Bye"},
    )
    InterviewQuestion.objects.create(interview=interview, sequence_number=1, question_text="Explain GIL.")

    # Turn 1: Chatterbox gRPC future times out
    entry1 = TranscriptEntry.objects.create(
        interview=interview,
        sequence_number=1,
        speaker=TranscriptEntry.SPEAKER_CANDIDATE,
        speaker_name=candidate.full_name,
        text="The GIL serializes bytecode execution in CPython.",
        timestamp=timezone.now(),
        is_processed=False,
    )

    timeout_future = MagicMock()
    timeout_future.result.side_effect = grpc.FutureTimeoutError()
    timeout_future.cancel.return_value = True
    mock_client = MagicMock()
    mock_client.synthesize.return_value = timeout_future
    provider = NVIDIAChatterboxTTSProvider(api_key="nvapi_test", timeout=25.0)

    with patch("interviews.services.dialogue_service.NemotronDialogueService.generate_dialogue_turn", return_value=DialogueTurnResponse(
        message="Follow-up on GIL.", response_type="follow_up", next_action="follow_up", evaluation_notes="ok"
    )), \
         patch("integrations.speech.factory.SpeechProviderFactory.get_tts_provider", return_value=provider), \
         patch("integrations.speech.tts.chatterbox.NVIDIAChatterboxTTSProvider._get_grpc_client", return_value=(MagicMock(), mock_client)):
        ai_res1 = TranscriptProcessingService.process_candidate_turn(str(interview.id), entry1.id)

    assert ai_res1 is None
    timeout_future.cancel.assert_called_once()
    interview.refresh_from_db()
    assert interview.is_ai_speaking is False
    # No false AI transcript persisted
    assert TranscriptEntry.objects.filter(interview=interview, speaker=TranscriptEntry.SPEAKER_AI).count() == 0
    # Failed InterviewEvent recorded
    failed_evt = InterviewEvent.objects.filter(
        interview=interview,
        event_type="live_ai_turn",
        processing_status=InterviewEvent.STATUS_FAILED,
    ).first()
    assert failed_evt is not None
    assert "tts_failed" in (failed_evt.error_message or "")
    # Turn lock released
    probe_lock = InterviewTurnLock(str(interview.id))
    assert probe_lock.acquire() is True
    probe_lock.release()

    # Turn 2: Subsequent candidate turn recovers cleanly
    entry2 = TranscriptEntry.objects.create(
        interview=interview,
        sequence_number=2,
        speaker=TranscriptEntry.SPEAKER_CANDIDATE,
        speaker_name=candidate.full_name,
        text="Multiprocessing uses separate memory spaces to bypass the GIL.",
        timestamp=timezone.now(),
        is_processed=False,
    )
    ok_future = MagicMock()
    ok_future.result.return_value = MagicMock(audio=make_dummy_wav(4800))
    mock_client.synthesize.return_value = ok_future

    with patch("interviews.services.dialogue_service.NemotronDialogueService.generate_dialogue_turn", return_value=DialogueTurnResponse(
        message="Great explanation!", response_type="question", next_action="continue", evaluation_notes="ok"
    )), \
         patch("integrations.speech.factory.SpeechProviderFactory.get_tts_provider", return_value=provider), \
         patch("integrations.speech.tts.chatterbox.NVIDIAChatterboxTTSProvider._get_grpc_client", return_value=(MagicMock(), mock_client)), \
         patch("interviews.services.meetstream_service.TranscriptProcessingService.stream_tts_audio_to_meet", return_value=True):
        ai_res2 = TranscriptProcessingService.process_candidate_turn(str(interview.id), entry2.id)

    assert ai_res2 is not None
    assert TranscriptEntry.objects.filter(interview=interview, speaker=TranscriptEntry.SPEAKER_AI).count() == 1


class TestChatterboxWavContainerPackaging:

    @patch("integrations.speech.tts.chatterbox.NVIDIAChatterboxTTSProvider._get_grpc_client")
    def test_single_segment_raw_pcm_is_wrapped_as_valid_wav(self, mock_client_getter):
        raw_pcm = struct.pack("<4800h", *([500] * 4800))
        mock_future = MagicMock()
        mock_future.result.return_value = MagicMock(audio=raw_pcm)
        mock_client = MagicMock()
        mock_client.synthesize.return_value = mock_future
        mock_client_getter.return_value = (MagicMock(), mock_client)

        provider = NVIDIAChatterboxTTSProvider(api_key="nvapi_test_key")
        result = provider.synthesize("Hello candidate.")

        assert result.audio_format == "audio/wav"
        assert result.audio_bytes[:4] == b"RIFF"
        assert result.audio_bytes[8:12] == b"WAVE"
        with wave.open(io.BytesIO(result.audio_bytes), "rb") as wf:
            assert wf.getnchannels() == 1
            assert wf.getsampwidth() == 2
            assert wf.getframerate() == 48000
            assert wf.getnframes() == 4800
            assert wf.readframes(4800) == raw_pcm

    @patch("integrations.speech.tts.chatterbox.NVIDIAChatterboxTTSProvider._get_grpc_client")
    def test_multi_segment_raw_pcm_is_concatenated_into_single_wav(self, mock_client_getter):
        raw_pcm_1 = struct.pack("<4800h", *([250] * 4800))
        raw_pcm_2 = struct.pack("<2400h", *([750] * 2400))
        f1 = MagicMock()
        f1.result.return_value = MagicMock(audio=raw_pcm_1)
        f2 = MagicMock()
        f2.result.return_value = MagicMock(audio=raw_pcm_2)
        mock_client = MagicMock()
        mock_client.synthesize.side_effect = [f1, f2]
        mock_client_getter.return_value = (MagicMock(), mock_client)

        provider = NVIDIAChatterboxTTSProvider(api_key="nvapi_test_key")
        long_text = ("This is a detailed sentence about distributed systems and Python concurrency. " * 8).strip()
        result = provider.synthesize(long_text)

        assert result.audio_format == "audio/wav"
        assert result.audio_bytes[:4] == b"RIFF"
        with wave.open(io.BytesIO(result.audio_bytes), "rb") as wf:
            assert wf.getnchannels() == 1
            assert wf.getsampwidth() == 2
            assert wf.getframerate() == 48000
            assert wf.getnframes() == 7200
            assert wf.readframes(7200) == raw_pcm_1 + raw_pcm_2

    @patch("integrations.speech.tts.chatterbox.NVIDIAChatterboxTTSProvider._get_grpc_client")
    def test_single_segment_already_wav_is_not_double_wrapped(self, mock_client_getter):
        valid_wav = make_dummy_wav(4800, sample_rate=48000)
        mock_future = MagicMock()
        mock_future.result.return_value = MagicMock(audio=valid_wav)
        mock_client = MagicMock()
        mock_client.synthesize.return_value = mock_future
        mock_client_getter.return_value = (MagicMock(), mock_client)

        provider = NVIDIAChatterboxTTSProvider(api_key="nvapi_test_key")
        result = provider.synthesize("Short prompt.")

        assert result.audio_bytes == valid_wav
        with wave.open(io.BytesIO(result.audio_bytes), "rb") as wf:
            assert wf.getnframes() == 4800

    def test_concatenate_wav_buffers_rejects_unaligned_pcm_and_empty_segment(self):
        with pytest.raises(AudioValidationError):
            concatenate_wav_buffers([b"\x01\x02\x03"])
        with pytest.raises(AudioValidationError):
            concatenate_wav_buffers([b""])
