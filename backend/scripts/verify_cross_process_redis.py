"""
Standalone Real Redis Cross-Process Channels Verification Script

Executes:
1. Verifies channel layer backend is channels_redis.core.RedisChannelLayer.
2. Creates a temporary mock test interview in database (or uses mock test UUID).
3. Connects an external WebSocket client to a live Daphne server running on localhost:8001.
4. From this separate process, publishes a diagnostic Channels event using get_channel_layer().group_send().
5. Verifies the WebSocket client receives the event via Memurai Redis pub/sub.
6. Verifies publisher PID != Daphne PID.
7. Cleans up test interview record and group registration.
"""

import os
import sys
import json
import time
import uuid
import asyncio
import django

# Setup Django environment
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
django.setup()

from django.conf import settings
from channels.layers import get_channel_layer
from accounts.models import User
from candidates.models import Candidate
from jobs.models import Job
from interviews.models import Interview


async def run_verification():
    import websockets

    publisher_pid = os.getpid()
    print(f"=== Cross-Process Channels Verification (Publisher PID: {publisher_pid}) ===")

    # 1. Verify Channels backend is channels_redis
    channel_layer = get_channel_layer()
    backend_class = f"{channel_layer.__class__.__module__}.{channel_layer.__class__.__name__}"
    print(f"[1] Configured Channel Layer: {backend_class}")
    assert "channels_redis" in backend_class, f"Expected channels_redis, got {backend_class}"

    # 2. Create isolated test user, candidate, job, interview
    from asgiref.sync import sync_to_async

    def create_test_records():
        test_token = f"diag_token_{uuid.uuid4().hex[:12]}"
        admin_user, _ = User.objects.get_or_create(
            email="diagnostic_admin@people-prime.com",
            defaults={"is_active": True}
        )
        candidate, _ = Candidate.objects.get_or_create(
            created_by=admin_user,
            email="diag_candidate@example.com",
            defaults={"full_name": "Diagnostic Candidate"}
        )
        job, _ = Job.objects.get_or_create(
            created_by=admin_user,
            title="Diagnostic Role",
            defaults={"description": "Test job for Channels verification"}
        )
        test_interview = Interview.objects.create(
            created_by=admin_user,
            candidate=candidate,
            job=job,
            status=Interview.STATUS_IN_PROGRESS,
            meeting_url="https://meet.google.com/diag-test",
            meetstream_bot_id="diag_bot_001",
            meetstream_webhook_token=test_token,
            plan_data={"bot_name": "AI Technical Interviewer"}
        )
        return test_interview, test_token

    test_interview, test_token = await sync_to_async(create_test_records)()
    interview_id = str(test_interview.id)
    group_name = f"meetstream_bridge_{interview_id}"
    print(f"[2] Created isolated test interview {interview_id} with group '{group_name}'")

    ws_url = f"ws://127.0.0.1:8001/meetstream/control/{interview_id}/{test_token}/"
    print(f"[3] Connecting WebSocket client to Daphne at {ws_url}...")

    received_data = None
    try:
        async with websockets.connect(ws_url, close_timeout=5) as ws:
            print("[4] WebSocket client connected and authenticated with Daphne!")

            # Small pause to allow RedisChannelLayer group_add to complete in Daphne
            await asyncio.sleep(0.5)

            # 5. Publish diagnostic event via Channels group_send from this process
            event_payload = {
                "test_id": "real_redis_cross_process_check",
                "message": "Hello from separate publisher process via Memurai Redis!",
                "timestamp": time.time(),
            }
            print(f"[5] Publishing 'meetstream.diagnostic.ping' to group '{group_name}' via RedisChannelLayer...")
            await channel_layer.group_send(
                group_name,
                {
                    "type": "meetstream.diagnostic.ping",
                    "sender_pid": publisher_pid,
                    "payload": event_payload,
                }
            )

            # 6. Receive diagnostic response forwarded by Daphne consumer
            print("[6] Waiting for forwarded message over WebSocket...")
            raw_response = await asyncio.wait_for(ws.recv(), timeout=5.0)
            received_data = json.loads(raw_response)
            print(f"[7] Received response payload: {json.dumps(received_data, indent=2)}")

    finally:
        # Cleanup test interview
        await sync_to_async(test_interview.delete)()
        print(f"[8] Cleaned up test interview record {interview_id}")

    # 7. Assertions
    assert received_data is not None, "Failed to receive diagnostic message!"
    assert received_data.get("type") == "diagnostic_pong"
    assert received_data.get("interview_id") == interview_id
    assert received_data.get("sender_pid") == publisher_pid
    daphne_pid = received_data.get("receiver_pid")
    print(f"[9] Verification Succeeded! Publisher PID={publisher_pid}, Daphne PID={daphne_pid}")
    assert publisher_pid != daphne_pid, f"Expected distinct processes, but got publisher={publisher_pid}, daphne={daphne_pid}"
    print("=== CROSS-PROCESS REDIS CHANNELS DELIVERY CONFIRMED ===")
    return {
        "channel_layer": backend_class,
        "publisher_pid": publisher_pid,
        "daphne_pid": daphne_pid,
        "received_payload": received_data,
    }


if __name__ == "__main__":
    result = asyncio.run(run_verification())
