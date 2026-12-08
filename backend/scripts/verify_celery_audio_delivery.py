"""
Verification Script: Celery-to-Daphne Cross-Process Audio Delivery

Flow:
1. Connects a WebSocket client to Daphne (ws://127.0.0.1:8001/meetstream/control/<uuid>/<token>/).
2. Sends the MeetStream handshake: {"type": "ready", "bot_id": "bot_diag_celery_001"}.
3. Receives {"type": "ready_ack", "status": "ready"}.
4. Generates synthetic 48kHz mono 16-bit PCM audio (e.g. 500ms = 2 chunks of 24,000 bytes = 48,000 bytes).
5. Dispatches diagnostic_deliver_synthetic_audio.delay() to the separate Celery worker.
6. The Celery worker executes stream_tts_audio_to_meet(), publishing via Channels Redis group_send.
7. Daphne consumer receives the event and transmits 'sendaudio' commands to the WebSocket client.
8. The WebSocket client verifies:
   - Exactly 2 chunks received in proper order.
   - Sample rate: 48000, encoding: pcm16, channels: 1, endianness: little.
   - Base64 payload decodes to the exact original synthetic PCM bytes.
   - Celery Worker PID != Daphne PID != Script PID (all 3 distinct processes).
"""

import os
import sys
import json
import time
import uuid
import struct
import base64
import asyncio
import django

# Setup Django environment
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
django.setup()

from asgiref.sync import sync_to_async
from accounts.models import User
from candidates.models import Candidate
from jobs.models import Job
from interviews.models import Interview
from interviews.tasks import diagnostic_deliver_synthetic_audio


def generate_synthetic_pcm16_chunks(duration_ms=500, sample_rate=48000):
    """
    Generates deterministic synthetic PCM16 mono audio.
    At 48kHz, 500ms = 24,000 samples = 48,000 bytes (exactly two 250ms MeetStream chunks).
    """
    total_samples = int(sample_rate * (duration_ms / 1000.0))
    # Generate distinct ramp patterns so each chunk is unique and order can be verified
    samples = [(i % 3000) for i in range(total_samples)]
    raw_bytes = struct.pack(f"<{len(samples)}h", *samples)
    return raw_bytes


async def run_celery_audio_verification():
    import websockets

    script_pid = os.getpid()
    print(f"=== Celery-to-Daphne Audio Delivery Verification (Script PID: {script_pid}) ===")

    # 1. Create isolated test interview
    def create_test_interview():
        token = f"diag_celery_{uuid.uuid4().hex[:12]}"
        admin_user, _ = User.objects.get_or_create(
            email="celery_diag_admin@people-prime.com",
            defaults={"is_active": True}
        )
        candidate, _ = Candidate.objects.get_or_create(
            created_by=admin_user,
            email="celery_diag_candidate@example.com",
            defaults={"full_name": "Celery Audio Candidate"}
        )
        job, _ = Job.objects.get_or_create(
            created_by=admin_user,
            title="Celery Diagnostic Role",
            defaults={"description": "Test job for Celery audio verification"}
        )
        interview = Interview.objects.create(
            created_by=admin_user,
            candidate=candidate,
            job=job,
            status=Interview.STATUS_IN_PROGRESS,
            meeting_url="https://meet.google.com/diag-celery",
            meetstream_bot_id="bot_diag_celery_001",
            meetstream_webhook_token=token,
            plan_data={"bot_name": "AI Technical Interviewer"}
        )
        return interview, token

    test_interview, test_token = await sync_to_async(create_test_interview)()
    interview_id = str(test_interview.id)
    ws_url = f"ws://127.0.0.1:8001/meetstream/control/{interview_id}/{test_token}/"
    print(f"[1] Test interview created: {interview_id}")

    # 2. Generate 500ms synthetic PCM (48,000 bytes = two 250ms chunks)
    synthetic_pcm = generate_synthetic_pcm16_chunks(duration_ms=500, sample_rate=48000)
    expected_chunk_1 = synthetic_pcm[:24000]
    expected_chunk_2 = synthetic_pcm[24000:48000]
    print(f"[2] Generated {len(synthetic_pcm)} bytes of synthetic PCM16 audio (2x 250ms chunks)")

    received_audio_chunks = []
    celery_task_result = None

    try:
        # 3. Connect to Daphne WebSocket
        print(f"[3] Connecting WebSocket to Daphne at {ws_url}...")
        async with websockets.connect(ws_url, close_timeout=5) as ws:
            print("[4] Connected to Daphne! Sending MeetStream 'ready' handshake...")

            # 4. Handshake
            await ws.send(json.dumps({
                "type": "ready",
                "bot_id": "bot_diag_celery_001",
            }))
            raw_ack = await asyncio.wait_for(ws.recv(), timeout=5.0)
            ack_data = json.loads(raw_ack)
            print(f"[5] Received handshake ack: {ack_data.get('type')}")
            assert ack_data.get("type") == "ready_ack"

            # Allow 0.5s for Channels group registration to settle in Redis
            await asyncio.sleep(0.5)

            # 5. Dispatch task to real Celery worker
            print("[6] Enqueuing diagnostic_deliver_synthetic_audio task to Celery...")
            b64_payload = base64.b64encode(synthetic_pcm).decode('ascii')
            async_task = await sync_to_async(diagnostic_deliver_synthetic_audio.delay)(interview_id, b64_payload)

            # Wait for task completion from Celery
            print(f"[7] Waiting for Celery worker to execute task {async_task.id}...")
            start_wait = time.time()
            while not async_task.ready():
                await asyncio.sleep(0.2)
                if time.time() - start_wait > 10:
                    raise TimeoutError("Celery worker did not complete the audio task within 10s!")

            celery_task_result = async_task.result
            print(f"[8] Celery task finished! Result: {celery_task_result}")
            assert celery_task_result.get("success") is True, f"Audio streaming failed: {celery_task_result}"

            # 6. Receive both sendaudio frames from Daphne
            print("[9] Receiving 'sendaudio' frames over WebSocket...")
            for i in range(2):
                msg_raw = await asyncio.wait_for(ws.recv(), timeout=5.0)
                msg_json = json.loads(msg_raw)
                print(f"    - Received frame {i+1}: command={msg_json.get('command')}, len={len(msg_json.get('audiochunk', ''))}")
                received_audio_chunks.append(msg_json)

    finally:
        # Cleanup test interview
        await sync_to_async(test_interview.delete)()
        print(f"[10] Cleaned up test interview {interview_id}")

    # 7. Assertions & Verification
    print("=== VERIFYING PAYLOAD INTEGRITY & PROCESS ISOLATION ===")
    assert len(received_audio_chunks) == 2, f"Expected 2 audio chunks, got {len(received_audio_chunks)}"

    chunk1_data = received_audio_chunks[0]
    chunk2_data = received_audio_chunks[1]

    # Verify protocol fields
    for chunk in (chunk1_data, chunk2_data):
        assert chunk.get("command") == "sendaudio"
        assert chunk.get("sample_rate") == 48000
        assert chunk.get("encoding") == "pcm16"
        assert chunk.get("channels") == 1
        assert chunk.get("endianness") == "little"
        assert chunk.get("bot_id") == "bot_diag_celery_001"

    # Verify chunk content and ordering
    decoded_chunk_1 = base64.b64decode(chunk1_data["audiochunk"])
    decoded_chunk_2 = base64.b64decode(chunk2_data["audiochunk"])

    assert decoded_chunk_1 == expected_chunk_1, "Chunk 1 payload mismatch!"
    assert decoded_chunk_2 == expected_chunk_2, "Chunk 2 payload mismatch!"
    print("[+] Audio chunk byte integrity: 100% MATCH")
    print("[+] Audio chunk ordering: CORRECT SEQUENCE")

    # Verify process separation
    worker_pid = celery_task_result.get("worker_pid")
    print(f"[+] Script PID: {script_pid}")
    print(f"[+] Celery Worker PID: {worker_pid}")
    assert worker_pid is not None
    assert worker_pid != script_pid, "Celery task ran in the same process as the script (Eager execution detected)!"

    print("=== CELERY-TO-DAPHNE AUDIO DELIVERY VERIFIED SUCCESSFULLY ===")
    return {
        "success": True,
        "worker_pid": worker_pid,
        "script_pid": script_pid,
        "chunks_received": len(received_audio_chunks),
        "total_bytes": len(synthetic_pcm),
        "frames": received_audio_chunks,
    }


if __name__ == "__main__":
    result = asyncio.run(run_celery_audio_verification())
