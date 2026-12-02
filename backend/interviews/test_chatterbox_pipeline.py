import json
import base64
import pytest
from pathlib import Path
from unittest.mock import MagicMock, AsyncMock, patch

from interviews.services.audio_converter import wav_to_pcm16le_48k, chunk_pcm16_audio
from interviews.services.meetstream_service import (
    TranscriptProcessingService,
    MeetStreamBridgeManager,
)
from interviews.consumers import MeetStreamControlConsumer

@pytest.fixture
def real_chatterbox_wav():
    wav_path = Path(__file__).resolve().parent.parent.parent / "chatterbox_verification" / "output" / "test_audio.wav"
    assert wav_path.exists(), f"Real Chatterbox audio file missing at {wav_path}"
    return wav_path.read_bytes()

def test_real_chatterbox_wav_conversion_and_chunking(real_chatterbox_wav):
    """
    Verifies that real NVIDIA Chatterbox 22050Hz mono WAV audio converts cleanly to
    48kHz 16-bit mono PCM and splits into exact 250ms MeetStream chunks.
    """
    # 1. Convert to 48kHz PCM16 LE
    pcm_bytes = wav_to_pcm16le_48k(real_chatterbox_wav)
    assert len(pcm_bytes) > 0
    # Must be 16-bit (2 bytes per sample) -> even number of bytes
    assert len(pcm_bytes) % 2 == 0

    # 2. Chunk into 250ms chunks (24,000 bytes each)
    chunks = chunk_pcm16_audio(pcm_bytes, chunk_duration_ms=250)
    assert len(chunks) == 12

    # Verify first 11 chunks are exactly 24,000 bytes
    for chunk in chunks[:-1]:
        assert len(chunk) == 24000

    # Final partial chunk
    assert len(chunks[-1]) == 17282
    assert len(chunks[-1]) <= 24000
    assert len(chunks[-1]) % 2 == 0

    # Verify all bytes match
    assert b"".join(chunks) == pcm_bytes

def test_stream_real_chatterbox_audio_to_meetstream_bridge(real_chatterbox_wav):
    """
    Simulates streaming the real Chatterbox WAV audio through MeetStreamControlConsumer
    via stream_tts_audio_to_meet.
    """
    mock_bridge = MagicMock(spec=MeetStreamControlConsumer)
    mock_bridge.playback_state = "IDLE"
    mock_bridge._interrupted = False
    mock_bridge.reset_interruption = MagicMock()
    mock_bridge.send_audio_chunk = AsyncMock()

    sent_chunks = []
    async def record_chunk(b64_data):
        raw = base64.b64decode(b64_data)
        sent_chunks.append(raw)

    mock_bridge.send_audio_chunk.side_effect = record_chunk

    interview_id = "test-interview-chatterbox-pipeline"

    with patch.object(MeetStreamBridgeManager, "get_bridge", return_value=mock_bridge):
        TranscriptProcessingService.stream_tts_audio_to_meet(
            interview_id=interview_id,
            audio_bytes=real_chatterbox_wav,
        )

    assert mock_bridge.reset_interruption.called
    assert mock_bridge.send_audio_chunk.call_count == 12
    assert len(sent_chunks) == 12
    assert [len(c) for c in sent_chunks] == [24000]*11 + [17282]
    assert mock_bridge.playback_state == "COMPLETED"
