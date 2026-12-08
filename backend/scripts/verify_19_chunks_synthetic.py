"""
Diagnostic Test: 19-Chunk Synthetic Audio Delivery & Byte Integrity Verification
(STRICT LOCAL ONLY - ZERO NVIDIA / CHATTERBOX / MEETSTREAM CALLS)

Verifies:
1. Generates 446,400 bytes of deterministic synthetic 48kHz 16-bit mono PCM (identical size to the live smoke test).
2. Verifies chunking produces exactly 19 chunks (18 full 24,000-byte chunks + 1 partial 14,400-byte chunk).
3. Connects diagnostic WebSocket client to Daphne.
4. Streams the 446,400 bytes through TranscriptProcessingService.stream_tts_audio_to_meet across Redis Channels.
5. Collects ALL 19 sendaudio frames on the WebSocket client.
6. Verifies:
   - Exactly 19 frames received.
   - Ordering is strictly sequential (1 to 19).
   - Frame 19 preserves the exact final partial chunk (14,400 bytes).
   - Base64-decoded concatenation of all 19 chunks matches the original 446,400 bytes byte-for-byte.
7. Teardown: Deletes test interview record.
"""

import os
import sys
import json
import uuid
import struct
import base64
import asyncio

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")

import django
django.setup()

import websockets
from asgiref.sync import sync_to_async
from accounts.models import User
from candidates.models import Candidate
from jobs.models import Job
from interviews.models import Interview
from interviews.services.audio_converter import chunk_pcm16_audio
from interviews.services.meetstream_service import TranscriptProcessingService


def generate_exact_synthetic_pcm(total_bytes=446400):
    """
    Generates deterministic synthetic PCM16 mono audio with non-repeating
    ramp pattern to strictly verify sequence, boundaries, and concatenation.
    """
    num_samples = total_bytes // 2
    samples = [(i % 16000) - 8000 for i in range(num_samples)]
    return struct.pack(f"<{len(samples)}h", *samples)


async def run_19_chunk_verification():
    print("=" * 70)
    print("19-CHUNK SYNTHETIC AUDIO DELIVERY & BYTE INTEGRITY VERIFICATION")
    print("=" * 70)

    total_bytes = 446400
    original_pcm = generate_exact_synthetic_pcm(total_bytes)
    assert len(original_pcm) == total_bytes

    expected_chunks = chunk_pcm16_audio(original_pcm, chunk_duration_ms=250)
    print(f"[1] Original PCM data: {len(original_pcm)} bytes")
    print(f"[2] Expected chunks count: {len(expected_chunks)}")
    assert len(expected_chunks) == 19
    for i in range(18):
        assert len(expected_chunks[i]) == 24000, f"Chunk {i+1} should be 24000 bytes"
    assert len(expected_chunks[18]) == 14400, f"Chunk 19 (partial) should be 14400 bytes, got {len(expected_chunks[18])}"
    print(f"[3] Chunk sizes verified: 18x 24,000 bytes + 1x {len(expected_chunks[18])} bytes partial chunk")

    # Setup diagnostic test fixture
    def create_fixture():
        admin, _ = User.objects.get_or_create(email="diag_19@people-prime.com", defaults={"is_active": True})
        candidate, _ = Candidate.objects.get_or_create(
            created_by=admin,
            email=f"diag_cand_{uuid.uuid4().hex[:6]}@example.com",
            defaults={"full_name": "Test Candidate"}
        )
        job, _ = Job.objects.get_or_create(
            created_by=admin,
            title="Audio Verification Engineer",
            defaults={"description": "Verify high-throughput audio pipelines"}
        )
        interview = Interview.objects.create(
            created_by=admin,
            candidate=candidate,
            job=job,
            status=Interview.STATUS_IN_PROGRESS,
            meeting_url="https://meet.google.com/diag-19-chunks",
            meetstream_bot_id="bot_diag_19_001",
            meetstream_webhook_token=f"tok_diag19_{uuid.uuid4().hex[:8]}",
            plan_data={"bot_name": "AI Technical Interviewer"}
        )
        return interview

    interview = await sync_to_async(create_fixture)()
    interview_id = str(interview.id)
    token = interview.meetstream_webhook_token
    bot_id = interview.meetstream_bot_id
    ws_url = f"ws://127.0.0.1:8001/meetstream/control/{interview_id}/{token}/"

    received_frames = []

    try:
        print(f"\n[4] Connecting WebSocket to Daphne ({ws_url})...")
        async with websockets.connect(ws_url, close_timeout=10) as ws:
            # Handshake
            await ws.send(json.dumps({"type": "ready", "bot_id": bot_id}))
            ack = json.loads(await asyncio.wait_for(ws.recv(), timeout=5.0))
            assert ack.get("type") == "ready_ack"
            print("  [+] Daphne WebSocket connected and ready_ack received.")

            await asyncio.sleep(0.5)

            # Stream the 446,400 bytes using real service method
            print("\n[5] Calling TranscriptProcessingService.stream_tts_audio_to_meet...")
            delivered = await sync_to_async(TranscriptProcessingService.stream_tts_audio_to_meet)(
                interview_id, original_pcm
            )
            print(f"  [+] stream_tts_audio_to_meet returned: {delivered}")
            assert delivered is True

            # Collect ALL 19 frames from the WebSocket
            print("\n[6] Collecting all incoming frames from Daphne WebSocket...")
            for idx in range(19):
                frame_raw = await asyncio.wait_for(ws.recv(), timeout=5.0)
                frame = json.loads(frame_raw)
                received_frames.append(frame)
                decoded_chunk = base64.b64decode(frame["audiochunk"])
                print(f"    - Frame {idx+1:02d}/19: command={frame['command']}, raw_chunk_bytes={len(decoded_chunk)}, b64_len={len(frame['audiochunk'])}")

            print(f"\n[7] Total frames collected by WebSocket client: {len(received_frames)}")

    finally:
        await sync_to_async(interview.delete)()
        print(f"[+] Cleaned up test interview {interview_id}")

    # VERIFICATION & ASSERTIONS
    print("\n" + "=" * 50)
    print("VERIFYING CHUNK INTEGRITY, ORDERING & RECONSTRUCTION")
    print("=" * 50)

    assert len(received_frames) == 19, f"Expected 19 frames, received {len(received_frames)}"

    reconstructed_pcm_chunks = []
    for idx, frame in enumerate(received_frames):
        assert frame.get("command") == "sendaudio"
        assert frame.get("sample_rate") == 48000
        assert frame.get("encoding") == "pcm16"
        assert frame.get("channels") == 1
        assert frame.get("endianness") == "little"
        assert frame.get("bot_id") == bot_id

        decoded_bytes = base64.b64decode(frame["audiochunk"])
        expected_bytes = expected_chunks[idx]

        assert decoded_bytes == expected_bytes, f"Chunk {idx+1} mismatch against expected chunk!"
        reconstructed_pcm_chunks.append(decoded_bytes)

    # Check partial chunk size specifically
    assert len(reconstructed_pcm_chunks[18]) == 14400, "Frame 19 must be exact partial chunk (14,400 bytes)"
    print("[+] Chunk 19 (partial chunk): 14,400 bytes verified preserved.")

    # Reconstruct full buffer
    reconstructed_full_pcm = b"".join(reconstructed_pcm_chunks)
    assert len(reconstructed_full_pcm) == total_bytes, f"Expected {total_bytes} bytes, reconstructed {len(reconstructed_full_pcm)}"
    assert reconstructed_full_pcm == original_pcm, "Reconstructed PCM does not match original PCM byte-for-byte!"

    print(f"[+] Total bytes received and reconstructed: {len(reconstructed_full_pcm)} / {total_bytes}")
    print("[+] Byte-for-byte fidelity: 100% EXACT MATCH")
    print("[+] Chunk sequence & ordering: STRICTLY SEQUENTIAL (1 to 19)")
    print("[+] Missing chunks: 0")
    print("[+] Duplicate chunks: 0")
    print("=" * 70)
    print("ALL 19 CHUNKS VERIFIED SUCCESSFULLY THROUGH REDIS CHANNELS & DAPHNE")
    print("=" * 70)


if __name__ == "__main__":
    asyncio.run(run_19_chunk_verification())
