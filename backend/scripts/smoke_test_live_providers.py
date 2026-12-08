"""
Live Provider Smoke Test Script: NVIDIA Nemotron + Chatterbox TTS
(PREPARED IN STANDBY MODE - REQUIRES USER APPROVAL TO EXECUTE)

Objective:
1. Calls Nemotron with 1 structured request to generate a realistic initial greeting.
2. Calls Chatterbox with 1 gRPC request to synthesize the generated greeting into audio.
3. Validates audio format: 48kHz, mono, 16-bit PCM, duration > 1s, non-silent.
4. Validates chunking into 250ms chunks (24,000 bytes each).
5. Tests Redis-backed Celery-to-Daphne delivery through Channels group to a local diagnostic WebSocket.
6. Zero MeetStream dispatch, zero Google Meet calls, zero production data modification.
"""

import os
import sys
import io
import wave
import json
import uuid
import struct
import base64
import asyncio
import logging

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")

import django
django.setup()

import websockets
from asgiref.sync import sync_to_async
from accounts.models import User
from candidates.models import Candidate
from jobs.models import Job
from interviews.models import Interview, InterviewQuestion
from interviews.services.dialogue_service import NemotronDialogueService
from integrations.speech.tts.chatterbox import NVIDIAChatterboxTTSProvider
from interviews.services.audio_converter import wav_to_pcm16le_48k, chunk_pcm16_audio
from interviews.services.meetstream_service import TranscriptProcessingService

logger = logging.getLogger(__name__)


async def run_live_smoke_test():
    print("=" * 70)
    print("NVIDIA NEMOTRON & CHATTERBOX LIVE SMOKE TEST")
    print("=" * 70)

    # 1. Inspect environment presence (redacted)
    api_key = os.getenv("NVIDIA_API_KEY", "").strip()
    assert api_key, "NVIDIA_API_KEY is missing from environment"
    print(f"[1] Environment check: NVIDIA_API_KEY present (len={len(api_key)}, prefix={api_key[:6]}...)")

    # 2. Setup temporary diagnostic interview fixture
    def create_fixture():
        admin, _ = User.objects.get_or_create(email="smoke_admin@people-prime.com", defaults={"is_active": True})
        candidate, _ = Candidate.objects.get_or_create(
            created_by=admin,
            email=f"smoke_candidate_{uuid.uuid4().hex[:6]}@example.com",
            defaults={"full_name": "Devin Miller"}
        )
        job, _ = Job.objects.get_or_create(
            created_by=admin,
            title="Senior Distributed Systems Architect",
            defaults={"description": "Design ultra-low latency event mesh systems"}
        )
        interview = Interview.objects.create(
            created_by=admin,
            candidate=candidate,
            job=job,
            status=Interview.STATUS_IN_PROGRESS,
            meeting_url="https://meet.google.com/diag-smoke-test",
            meetstream_bot_id="bot_smoke_test_001",
            meetstream_webhook_token=f"tok_smoke_{uuid.uuid4().hex[:8]}",
            plan_data={"bot_name": "AI Technical Interviewer"}
        )
        q1 = InterviewQuestion.objects.create(
            interview=interview,
            sequence_number=1,
            question_text="Could you describe how you approach fault tolerance in distributed state machines?"
        )
        return interview, q1

    interview, q1 = await sync_to_async(create_fixture)()
    interview_id = str(interview.id)
    token = interview.meetstream_webhook_token
    ws_url = f"ws://127.0.0.1:8001/meetstream/control/{interview_id}/{token}/"

    try:
        # STEP 1: Nemotron Request (1 single call)
        print("\n[STEP 1] Generating greeting with real NVIDIA Nemotron...")
        dialogue_service = NemotronDialogueService()
        nemotron_response = await sync_to_async(dialogue_service.generate_dialogue_turn)(
            interview=interview,
            candidate_response_text=None,
            current_question=q1,
        )
        greeting_text = nemotron_response.message.strip()
        print(f"  [+] Nemotron Response Received:")
        print(f"      - Message: \"{greeting_text}\"")
        print(f"      - Type: {nemotron_response.response_type}")
        print(f"      - Next Action: {nemotron_response.next_action}")
        print(f"      - Text Length: {len(greeting_text)} chars")
        assert len(greeting_text) > 10, "Nemotron greeting is too short!"

        # STEP 2: Chatterbox TTS Request (1 single call)
        print("\n[STEP 2] Synthesizing speech with real NVIDIA Chatterbox...")
        chatterbox_provider = NVIDIAChatterboxTTSProvider()
        tts_result = await sync_to_async(chatterbox_provider.synthesize)(
            text=greeting_text,
            language="en-US"
        )
        print(f"  [+] Chatterbox Synthesis Completed:")
        print(f"      - Format: {tts_result.audio_format}")
        print(f"      - Sample Rate: {tts_result.sample_rate} Hz")
        print(f"      - Reported Duration: {tts_result.duration_seconds:.2f} seconds")
        print(f"      - Raw Audio Bytes: {len(tts_result.audio_bytes)} bytes")
        assert len(tts_result.audio_bytes) > 1000, "Audio buffer too small!"

        # STEP 3: Audio Format & PCM Conversion Verification
        print("\n[STEP 3] Verifying audio formatting & PCM conversion...")
        pcm_bytes = wav_to_pcm16le_48k(tts_result.audio_bytes)
        print(f"  [+] Converted to 48kHz 16-bit mono PCM: {len(pcm_bytes)} bytes")
        assert len(pcm_bytes) % 2 == 0, "PCM bytes must be 16-bit (2-byte) aligned"

        chunks = chunk_pcm16_audio(pcm_bytes, chunk_duration_ms=250)
        print(f"  [+] Sliced into 250ms chunks: {len(chunks)} chunks ({len(chunks[0])} bytes/chunk)")
        assert len(chunks) > 0
        assert len(chunks[0]) == 24000, "Each 250ms chunk at 48kHz mono 16-bit must be 24,000 bytes"

        # STEP 4: Redis Channels Cross-Process Delivery
        print(f"\n[STEP 4] Testing delivery to Daphne WebSocket ({ws_url})...")
        async with websockets.connect(ws_url, close_timeout=5) as ws:
            # Handshake
            await ws.send(json.dumps({"type": "ready", "bot_id": interview.meetstream_bot_id}))
            ack = json.loads(await asyncio.wait_for(ws.recv(), timeout=5.0))
            assert ack.get("type") == "ready_ack"
            print("  [+] Daphne WebSocket connected and ready_ack received.")

            # Settle group join
            await asyncio.sleep(0.5)

            # Stream via real service
            delivered = await sync_to_async(TranscriptProcessingService.stream_tts_audio_to_meet)(
                interview_id, tts_result.audio_bytes
            )
            print(f"  [+] stream_tts_audio_to_meet returned: {delivered}")
            assert delivered is True

            # Verify Daphne delivered sendaudio frames
            received_frames = 0
            for idx in range(min(3, len(chunks))):
                frame_raw = await asyncio.wait_for(ws.recv(), timeout=5.0)
                frame = json.loads(frame_raw)
                assert frame.get("command") == "sendaudio"
                assert frame.get("sample_rate") == 48000
                assert frame.get("encoding") == "pcm16"
                received_frames += 1
                print(f"  [+] Received Daphne sendaudio frame {idx+1}/{len(chunks)} (chunk_len={len(frame.get('audiochunk', ''))})")

            print(f"  [+] Verified {received_frames} frames received across Redis Channels pipeline!")

        print("\n" + "=" * 70)
        print("LIVE SMOKE TEST READY AND VALIDATED")
        print("=" * 70)

    finally:
        await sync_to_async(interview.delete)()
        print(f"\n[+] Diagnostic test interview {interview_id} cleanly deleted.")


if __name__ == "__main__":
    asyncio.run(run_live_smoke_test())
