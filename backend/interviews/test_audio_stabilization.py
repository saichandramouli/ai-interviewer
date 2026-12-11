import io
import math
import struct
import uuid
import wave
from unittest.mock import patch

import av
import pytest
from django.test import override_settings

from accounts.models import User
from candidates.models import Candidate
from integrations.speech.base import TTSResult
from integrations.speech.factory import SpeechProviderFactory
from interviews.models import CandidateInterviewAccessToken, Interview, InterviewQuestion
from interviews.services.audio_converter import (
    AudioConversionError,
    chunk_pcm16_audio,
    decode_to_pcm16le_48k,
    wav_to_pcm16le_48k,
)
from jobs.models import Job


def _sine_pcm16(sample_rate: int = 16000, duration_s: float = 0.25, freq: float = 440.0) -> bytes:
    n = int(sample_rate * duration_s)
    samples = [int(12000 * math.sin(2.0 * math.pi * freq * i / sample_rate)) for i in range(n)]
    return struct.pack(f"<{n}h", *samples)


def _make_wav_bytes(sample_rate: int = 16000, channels: int = 1, duration_s: float = 0.25) -> bytes:
    pcm = _sine_pcm16(sample_rate=sample_rate, duration_s=duration_s)
    if channels == 2:
        mono = struct.unpack(f"<{len(pcm)//2}h", pcm)
        stereo = []
        for s in mono:
            stereo.extend((s, s))
        pcm = struct.pack(f"<{len(stereo)}h", *stereo)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm)
    return buf.getvalue()


def _encode_with_pyav(container_fmt: str, codec_name: str, sample_rate: int, duration_s: float = 0.25) -> bytes:
    buf = io.BytesIO()
    pcm = _sine_pcm16(sample_rate=sample_rate, duration_s=duration_s)

    with av.open(buf, mode="w", format=container_fmt) as container:
        stream = container.add_stream(codec_name, rate=sample_rate)
        stream.layout = "mono"
        frame_samples = getattr(stream.codec_context, "frame_size", 0) or 960
        chunk_bytes = frame_samples * 2
        for start in range(0, len(pcm), chunk_bytes):
            chunk = pcm[start : start + chunk_bytes]
            if len(chunk) < chunk_bytes:
                chunk = chunk + b"\x00" * (chunk_bytes - len(chunk))
            frame = av.AudioFrame(format="s16", layout="mono", samples=frame_samples)
            frame.sample_rate = sample_rate
            frame.planes[0].update(chunk)
            for pkt in stream.encode(frame):
                container.mux(pkt)
        for pkt in stream.encode(None):
            container.mux(pkt)
    return buf.getvalue()


def test_decode_real_wav_stereo_16k_to_48k_mono_pcm16():
    wav_bytes = _make_wav_bytes(sample_rate=16000, channels=2, duration_s=0.25)
    pcm = wav_to_pcm16le_48k(wav_bytes, content_type="audio/wav")
    # 0.25s * 48000 * 2 bytes = 24000 bytes
    assert len(pcm) == pytest.approx(24000, abs=192)
    chunks = chunk_pcm16_audio(pcm, chunk_duration_ms=250)
    assert len(chunks) >= 1


def test_decode_real_mp3_fixture_with_pyav():
    mp3_bytes = _encode_with_pyav("mp3", "libmp3lame", sample_rate=44100, duration_s=0.3)
    pcm = decode_to_pcm16le_48k(mp3_bytes, content_type="audio/mpeg")
    # 0.3s @ 48kHz mono s16 ~= 28,800 bytes (MP3 padding adds slightly)
    assert len(pcm) >= 24000
    assert len(pcm) % 2 == 0


def test_decode_real_webm_opus_fixture_with_pyav():
    webm_bytes = _encode_with_pyav("webm", "libopus", sample_rate=48000, duration_s=0.3)
    pcm = decode_to_pcm16le_48k(webm_bytes, content_type="audio/webm;codecs=opus")
    assert len(pcm) >= 24000
    assert len(pcm) % 2 == 0


def test_rejects_corrupt_or_empty_audio_never_treats_as_raw_pcm():
    with pytest.raises(AudioConversionError):
        wav_to_pcm16le_48k(b"")
    with pytest.raises(AudioConversionError):
        wav_to_pcm16le_48k(b"not-a-valid-audio-stream-1234567890")
    with pytest.raises(AudioConversionError):
        decode_to_pcm16le_48k(b"\xff\xfb\x00\x00invalid", content_type="audio/mpeg")


def test_speech_factory_rejects_unknown_and_non_debug_mock():
    with override_settings(DEBUG=False), patch.dict(
        "os.environ", {"PYTEST_CURRENT_TEST": "", "TTS_PROVIDER": "mock", "STT_PROVIDER": "mock"}
    ):
        with pytest.raises(ValueError, match="not permitted"):
            SpeechProviderFactory.get_tts_provider()
        with pytest.raises(ValueError, match="not permitted"):
            SpeechProviderFactory.get_stt_provider()

    with patch.dict("os.environ", {"TTS_PROVIDER": "unknown_xyz", "STT_PROVIDER": "unknown_abc"}):
        with pytest.raises(ValueError, match="Unsupported TTS provider"):
            SpeechProviderFactory.get_tts_provider()
        with pytest.raises(ValueError, match="Unsupported STT provider"):
            SpeechProviderFactory.get_stt_provider()


@pytest.mark.django_db
def test_candidate_views_reject_empty_audio_and_empty_tts(client):
    suffix = uuid.uuid4().hex[:6]
    user = User.objects.create_user(email=f"aud_{suffix}@example.com", password="TestPassword123!", is_active=True)
    cand = Candidate.objects.create(
        created_by=user,
        full_name="Audio Test",
        email=f"cand_aud_{suffix}@example.com",
        consent_status=Candidate.CONSENT_GRANTED,
    )
    job = Job.objects.create(created_by=user, title="Backend Dev", description="Python")
    iv = Interview.objects.create(
        created_by=user,
        candidate=cand,
        job=job,
        status=Interview.STATUS_IN_PROGRESS,
        plan_data={"introduction": "Hello", "closing_statement": "Bye"},
    )
    InterviewQuestion.objects.create(interview=iv, sequence_number=1, question_text="Explain GIL.")
    raw_tok = f"tok_aud_{uuid.uuid4().hex[:12]}"
    CandidateInterviewAccessToken.objects.create(
        interview=iv,
        token_hash=CandidateInterviewAccessToken.hash_token(raw_tok),
        expires_at="2099-01-01T00:00:00Z",
    )

    from django.core.files.uploadedfile import SimpleUploadedFile

    empty_file = SimpleUploadedFile("empty.wav", b"", content_type="audio/wav")
    resp = client.post(
        "/api/v1/candidate/submit-turn/",
        {"audio": empty_file},
        HTTP_AUTHORIZATION=f"Bearer {raw_tok}",
    )
    assert resp.status_code == 400
    assert resp.json()["error_code"] == "EMPTY_AUDIO"

    with patch("interviews.candidate_views.SpeechProviderFactory.get_tts_provider") as mock_get_tts:
        mock_get_tts.return_value.synthesize.return_value = TTSResult(
            audio_bytes=b"",
            audio_format="audio/wav",
            duration_seconds=0.0,
            sample_rate=48000,
            provider_name="mock",
            metadata={},
        )
        tts_resp = client.post(
            "/api/v1/candidate/synthesize-speech/",
            {"message": "Hello candidate"},
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {raw_tok}",
        )
        assert tts_resp.status_code == 502
        assert tts_resp.json()["error_code"] == "EMPTY_TTS_AUDIO"


def test_deepgram_missing_api_key_raises_config_error():
    from integrations.speech.base import STTError

    with patch.dict("os.environ", {"STT_PROVIDER": "deepgram", "DEEPGRAM_API_KEY": "", "STT_API_KEY": ""}):
        with pytest.raises(STTError) as exc_info:
            SpeechProviderFactory.get_stt_provider()
        assert exc_info.value.error_code == "STT_AUTH_MISSING"


def test_production_vad_asset_serving_mime_types_and_traversal_guard(client, tmp_path):
    vad_dir = tmp_path / "vad"
    vad_dir.mkdir(parents=True)
    (vad_dir / "silero_vad_v5.onnx").write_bytes(b"onnx-bytes")
    (vad_dir / "vad.worklet.bundle.min.js").write_bytes(b"console.log('worklet');")
    (vad_dir / "ort-wasm-simd-threaded.wasm").write_bytes(b"\x00asm\x01\x00\x00\x00")
    (vad_dir / "ort-wasm-simd-threaded.mjs").write_bytes(b"export default {};")

    expected = [
        ("/vad/silero_vad_v5.onnx", "application/octet-stream"),
        ("/vad/vad.worklet.bundle.min.js", "application/javascript"),
        ("/vad/ort-wasm-simd-threaded.wasm", "application/wasm"),
        ("/vad/ort-wasm-simd-threaded.mjs", "application/javascript"),
    ]

    with override_settings(FRONTEND_DIST_DIR=str(tmp_path)):
        for url_path, expected_mime in expected:
            resp = client.get(url_path)
            assert resp.status_code == 200, f"Expected 200 for {url_path}, got {resp.status_code}"
            assert resp["Content-Type"].split(";")[0].strip() == expected_mime
            resp.close()

        from django.http import Http404
        from django.test import RequestFactory
        from config.views import serve_frontend_vad_asset

        req = RequestFactory().get("/vad/../secret.txt")
        with pytest.raises(Http404):
            serve_frontend_vad_asset(req, "../secret.txt")
