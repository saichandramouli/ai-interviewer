import asyncio
import pytest
import json
import base64
import struct
from unittest.mock import MagicMock, patch, AsyncMock
from channels.testing import WebsocketCommunicator
from django.test import override_settings
from django.utils import timezone
from asgiref.sync import sync_to_async

from accounts.models import User
from candidates.models import Candidate
from jobs.models import Job
from interviews.models import Interview, TranscriptEntry
from interviews.routing import websocket_urlpatterns
from interviews.services.audio_converter import pcm_to_pcm16le_48k, wav_to_pcm16le_48k, chunk_pcm16_audio
from interviews.services.meetstream_service import TranscriptProcessingService
from interviews.consumers import MeetStreamBridgeManager, MeetStreamControlConsumer
from config.asgi import application


@pytest.fixture
def recruiter_user(db):
    return User.objects.create_user(
        email="bridge_recruiter@people-prime.com",
        password="TestPassword123!",
        is_active=True,
    )


@pytest.fixture
def candidate_obj(db, recruiter_user):
    return Candidate.objects.create(
        created_by=recruiter_user,
        full_name="Alex Smith",
        email="alex.smith@example.com",
        phone_number="+15551234567",
    )


@pytest.fixture
def job_obj(db, recruiter_user):
    return Job.objects.create(
        created_by=recruiter_user,
        title="Backend Infrastructure Engineer",
        description="Design and operate WebSocket media infrastructure.",
    )


@pytest.fixture
def interview_obj(db, recruiter_user, candidate_obj, job_obj):
    return Interview.objects.create(
        created_by=recruiter_user,
        candidate=candidate_obj,
        job=job_obj,
        status=Interview.STATUS_IN_PROGRESS,
        meeting_url="https://meet.google.com/test-audio-bridge",
        meetstream_bot_id="bot_audio_bridge_001",
        meetstream_webhook_token="bridge_token_secret_12345",
        plan_data={"bot_name": "AI Technical Interviewer"},
    )


def generate_test_pcm16(num_samples=4800, sample_rate=48000):
    """Generates 100ms of 48kHz mono 16-bit PCM samples."""
    samples = [int(1000 * (i % 10)) for i in range(num_samples)]
    return struct.pack(f"<{len(samples)}h", *samples)


class TestAudioConversionAndChunking:

    def test_pcm16_passthrough_when_already_48k(self):
        raw = generate_test_pcm16(4800)
        converted = pcm_to_pcm16le_48k(raw, source_rate=48000, source_channels=1, source_width=2)
        assert converted == raw

    def test_stereo_to_mono_and_resampling(self):
        # 16kHz stereo -> 48kHz mono
        stereo_samples = [100, 200, 300, 400]
        stereo_bytes = struct.pack(f"<{len(stereo_samples)}h", *stereo_samples)
        converted = pcm_to_pcm16le_48k(stereo_bytes, source_rate=16000, source_channels=2, source_width=2)
        assert len(converted) > 0
        assert len(converted) % 2 == 0  # 16-bit aligned

    def test_audio_chunking_divides_properly(self):
        # 48,000 samples = 1 sec = 96,000 bytes
        raw_1sec = generate_test_pcm16(48000)
        assert len(raw_1sec) == 96000
        # 250ms chunks -> 4 chunks
        chunks = chunk_pcm16_audio(raw_1sec, chunk_duration_ms=250)
        assert len(chunks) == 4
        assert len(chunks[0]) == 24000


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
class TestMeetStreamWebSocketBridge:

    async def test_control_websocket_handshake_and_registration(self, interview_obj):
        path = f"/meetstream/control/{interview_obj.id}/{interview_obj.meetstream_webhook_token}/"
        communicator = WebsocketCommunicator(application, path)
        connected, subprotocol = await communicator.connect()
        assert connected is True

        # Check registered in bridge manager
        bridge = MeetStreamBridgeManager.get_bridge(str(interview_obj.id))
        assert bridge is not None

        # Send MeetStream "ready" handshake (transport readiness only; must NOT trigger greeting before InMeeting)
        handshake = {
            "type": "ready",
            "bot_id": "bot_audio_bridge_001",
        }
        with patch("interviews.tasks.trigger_initial_ai_greeting.delay") as mock_greeting_delay:
            await communicator.send_json_to(handshake)

            # Verify ready_ack is received from backend
            ack = await communicator.receive_json_from()
            assert ack["type"] == "ready_ack"
            assert ack["status"] == "ready"
            assert ack["interview_id"] == str(interview_obj.id)
            assert ack["bot_id"] == "bot_audio_bridge_001"

            await asyncio.sleep(0.05)
            mock_greeting_delay.assert_not_called()

        # Disconnect
        await communicator.disconnect()
        assert MeetStreamBridgeManager.get_bridge(str(interview_obj.id)) is None

    async def test_invalid_token_rejects_websocket(self, interview_obj):
        path = f"/meetstream/control/{interview_obj.id}/invalid_wrong_token/"
        communicator = WebsocketCommunicator(application, path)
        connected, subprotocol = await communicator.connect()
        assert connected is False

    async def test_constant_time_websocket_token_verification_edge_cases(self, interview_obj):
        consumer = MeetStreamControlConsumer()
        # Correct token
        assert await sync_to_async(consumer._get_interview)(str(interview_obj.id), interview_obj.meetstream_webhook_token) is not None
        # Incorrect token
        assert await sync_to_async(consumer._get_interview)(str(interview_obj.id), "wrong_token") is None
        # Missing / empty / whitespace token
        assert await sync_to_async(consumer._get_interview)(str(interview_obj.id), "") is None
        assert await sync_to_async(consumer._get_interview)(str(interview_obj.id), None) is None
        assert await sync_to_async(consumer._get_interview)(str(interview_obj.id), "tok with space") is None
        # Malformed non-ASCII token (must safely return None without TypeError from compare_digest)
        assert await sync_to_async(consumer._get_interview)(str(interview_obj.id), "malformed_ünîcødê_🔐") is None

    async def test_sendaudio_payload_delivery(self, interview_obj):
        path = f"/meetstream/control/{interview_obj.id}/{interview_obj.meetstream_webhook_token}/"
        communicator = WebsocketCommunicator(application, path)
        connected, _ = await communicator.connect()
        assert connected is True

        bridge = MeetStreamBridgeManager.get_bridge(str(interview_obj.id))
        bridge.bot_id = "bot_audio_bridge_001"

        # Stream test audio chunk
        test_chunk = generate_test_pcm16(2400)
        b64_chunk = base64.b64encode(test_chunk).decode('ascii')
        await bridge.send_audio_chunk(b64_chunk)

        msg = await communicator.receive_json_from()
        assert msg["command"] == "sendaudio"
        assert msg["bot_id"] == "bot_audio_bridge_001"
        assert msg["sample_rate"] == 48000
        assert msg["audiochunk"] == b64_chunk
        assert msg["encoding"] == "pcm16"

        await communicator.disconnect()

    async def test_interrupt_playback_command(self, interview_obj):
        path = f"/meetstream/control/{interview_obj.id}/{interview_obj.meetstream_webhook_token}/"
        communicator = WebsocketCommunicator(application, path)
        connected, _ = await communicator.connect()
        assert connected is True

        bridge = MeetStreamBridgeManager.get_bridge(str(interview_obj.id))
        bridge.bot_id = "bot_audio_bridge_001"

        await bridge.interrupt_playback()

        msg = await communicator.receive_json_from()
        assert msg["command"] == "interrupt"
        assert msg["bot_id"] == "bot_audio_bridge_001"
        assert msg["action"] == "clear_audio_queue"
        assert bridge.playback_state == "INTERRUPTED"

        # Check subsequent chunk suppressed
        await bridge.send_audio_chunk("suppressed_chunk")
        # Nothing should be delivered
        assert await communicator.receive_nothing() is True

        await communicator.disconnect()

    async def test_interview_isolation_and_reconnection(self, interview_obj, recruiter_user, candidate_obj, job_obj):
        # Create second interview
        interview_2 = await sync_to_async(Interview.objects.create)(
            created_by=recruiter_user,
            candidate=candidate_obj,
            job=job_obj,
            status=Interview.STATUS_IN_PROGRESS,
            meeting_url="https://meet.google.com/test-audio-bridge-2",
            meetstream_bot_id="bot_audio_bridge_002",
            meetstream_webhook_token="bridge_token_secret_67890",
            plan_data={"bot_name": "AI Technical Interviewer"},
        )

        path_1 = f"/meetstream/control/{interview_obj.id}/{interview_obj.meetstream_webhook_token}/"
        path_2 = f"/meetstream/control/{interview_2.id}/{interview_2.meetstream_webhook_token}/"

        comm_1 = WebsocketCommunicator(application, path_1)
        comm_2 = WebsocketCommunicator(application, path_2)

        conn_1, _ = await comm_1.connect()
        conn_2, _ = await comm_2.connect()

        assert conn_1 is True
        assert conn_2 is True

        bridge_1 = MeetStreamBridgeManager.get_bridge(str(interview_obj.id))
        bridge_2 = MeetStreamBridgeManager.get_bridge(str(interview_2.id))

        assert bridge_1 is not None
        assert bridge_2 is not None
        assert bridge_1 != bridge_2

        # Verify cross-interview audio cannot leak
        test_chunk = generate_test_pcm16(2400)
        b64_chunk = base64.b64encode(test_chunk).decode('ascii')
        await bridge_1.send_audio_chunk(b64_chunk)

        # comm_1 receives the chunk
        msg_1 = await comm_1.receive_json_from()
        assert msg_1["command"] == "sendaudio"

        # comm_2 receives nothing
        assert await comm_2.receive_nothing() is True

        # Disconnecting interview 1 does not affect interview 2
        await comm_1.disconnect()
        assert MeetStreamBridgeManager.get_bridge(str(interview_obj.id)) is None
        assert MeetStreamBridgeManager.get_bridge(str(interview_2.id)) is not None

        # Clean up interview 2
        await comm_2.disconnect()
        assert MeetStreamBridgeManager.get_bridge(str(interview_2.id)) is None

    def test_audio_streaming_returns_false_when_no_bridge_exists(self, interview_obj):
        MeetStreamBridgeManager.clear_all()
        # Should log critical error and return False without raising uncaught exceptions
        result = TranscriptProcessingService.stream_tts_audio_to_meet(
            interview_id=str(interview_obj.id),
            audio_bytes=generate_test_pcm16(2400)
        )
        assert result is False

    @pytest.mark.parametrize("event_type", ("ready", "connected"))
    async def test_handshake_matching_bot_id_succeeds_and_triggers_greeting(self, interview_obj, event_type):
        from interviews.models import InterviewEvent
        MeetStreamBridgeManager.clear_all()
        # Simulate meeting admission already observed before WS handshake
        await sync_to_async(InterviewEvent.objects.create)(
            interview=interview_obj,
            event_type="meetstream_meeting_admitted",
            idempotency_key=f"meeting_admitted_{interview_obj.id}",
            processing_status=InterviewEvent.STATUS_PROCESSED,
            payload={"bot_id": interview_obj.meetstream_bot_id, "raw_state": "InMeeting", "greeting_dispatch_claimed": False},
        )
        interview_obj.bot_status = "in_call"
        await sync_to_async(interview_obj.save)(update_fields=["bot_status"])

        path = f"/meetstream/control/{interview_obj.id}/{interview_obj.meetstream_webhook_token}/"
        communicator = WebsocketCommunicator(application, path)
        connected, _ = await communicator.connect()
        assert connected is True

        with patch("interviews.tasks.trigger_initial_ai_greeting.delay") as mock_greeting_delay:
            await communicator.send_json_to({"type": event_type, "bot_id": interview_obj.meetstream_bot_id})
            ack = await communicator.receive_json_from()
            assert ack["type"] == "ready_ack"
            assert ack["bot_id"] == interview_obj.meetstream_bot_id

            for _ in range(50):
                if mock_greeting_delay.called:
                    break
                await asyncio.sleep(0.01)
            mock_greeting_delay.assert_called_once_with(str(interview_obj.id))

        await sync_to_async(interview_obj.refresh_from_db)()
        assert interview_obj.meetstream_bot_id == "bot_audio_bridge_001"
        assert interview_obj.bot_status == "in_call"
        await communicator.disconnect()

    @pytest.mark.parametrize("event_type", ("ready", "connected"))
    async def test_handshake_mismatched_bot_id_rejected_and_no_greeting(self, interview_obj, event_type):
        MeetStreamBridgeManager.clear_all()
        path = f"/meetstream/control/{interview_obj.id}/{interview_obj.meetstream_webhook_token}/"
        communicator = WebsocketCommunicator(application, path)
        connected, _ = await communicator.connect()
        assert connected is True

        bridge = MeetStreamBridgeManager.get_bridge(str(interview_obj.id))
        assert bridge.bot_id == "bot_audio_bridge_001"

        with patch("interviews.tasks.trigger_initial_ai_greeting.delay") as mock_greeting_delay:
            await communicator.send_json_to({"type": event_type, "bot_id": "bot_rogue_override_999"})
            assert await communicator.receive_nothing(timeout=0.2) is True
            mock_greeting_delay.assert_not_called()

        # Authenticated bot identity must NEVER be replaced in memory, registry, or DB
        assert bridge.bot_id == "bot_audio_bridge_001"
        assert MeetStreamBridgeManager.get_interview_id_for_bot("bot_rogue_override_999") is None
        await sync_to_async(interview_obj.refresh_from_db)()
        assert interview_obj.meetstream_bot_id == "bot_audio_bridge_001"

        await communicator.disconnect()

    async def test_handshake_missing_bot_id_and_malformed_messages_safe(self, interview_obj, recruiter_user, candidate_obj, job_obj):
        MeetStreamBridgeManager.clear_all()
        path = f"/meetstream/control/{interview_obj.id}/{interview_obj.meetstream_webhook_token}/"
        communicator = WebsocketCommunicator(application, path)
        connected, _ = await communicator.connect()
        assert connected is True

        bridge = MeetStreamBridgeManager.get_bridge(str(interview_obj.id))

        with patch("interviews.tasks.trigger_initial_ai_greeting.delay") as mock_greeting_delay:
            # Explicit blank bot_id, non-string bot_id, non-dict JSON, invalid JSON -> all rejected safely
            await communicator.send_json_to({"type": "connected", "bot_id": ""})
            await communicator.send_json_to({"type": "ready", "bot_id": "   "})
            await communicator.send_json_to({"type": "ready", "bot_id": ["evil_list"]})
            await communicator.send_to(text_data=json.dumps(["not", "an", "object"]))
            await communicator.send_to(text_data="{malformed-json")

            assert await communicator.receive_nothing(timeout=0.2) is True
            mock_greeting_delay.assert_not_called()

        assert bridge.bot_id == "bot_audio_bridge_001"
        await communicator.disconnect()

        # Unbound interview (no stored meetstream_bot_id) must reject omitted bot_id too
        unbound_int = await sync_to_async(Interview.objects.create)(
            created_by=recruiter_user,
            candidate=candidate_obj,
            job=job_obj,
            status=Interview.STATUS_CALLING,
            meetstream_bot_id=None,
            meetstream_webhook_token="unbound_tok_secret_123",
        )
        unbound_comm = WebsocketCommunicator(
            application,
            f"/meetstream/control/{unbound_int.id}/{unbound_int.meetstream_webhook_token}/",
        )
        conn_u, _ = await unbound_comm.connect()
        assert conn_u is True
        with patch("interviews.tasks.trigger_initial_ai_greeting.delay") as mock_unbound_delay:
            await unbound_comm.send_json_to({"type": "ready"})
            await unbound_comm.send_json_to({"type": "connected"})
            assert await unbound_comm.receive_nothing(timeout=0.2) is True
            mock_unbound_delay.assert_not_called()
        await unbound_comm.disconnect()

    @pytest.mark.parametrize("event_type", ("ready", "connected"))
    async def test_handshake_omitted_bot_id_allowed_on_bound_connection(self, interview_obj, event_type):
        from interviews.models import InterviewEvent
        MeetStreamBridgeManager.clear_all()
        await sync_to_async(InterviewEvent.objects.create)(
            interview=interview_obj,
            event_type="meetstream_meeting_admitted",
            idempotency_key=f"meeting_admitted_{interview_obj.id}",
            processing_status=InterviewEvent.STATUS_PROCESSED,
            payload={"bot_id": interview_obj.meetstream_bot_id, "raw_state": "InMeeting", "greeting_dispatch_claimed": False},
        )
        interview_obj.bot_status = "in_call"
        await sync_to_async(interview_obj.save)(update_fields=["bot_status"])

        path = f"/meetstream/control/{interview_obj.id}/{interview_obj.meetstream_webhook_token}/"
        communicator = WebsocketCommunicator(application, path)
        connected, _ = await communicator.connect()
        assert connected is True

        with patch("interviews.tasks.trigger_initial_ai_greeting.delay") as mock_greeting_delay:
            await communicator.send_json_to({"type": event_type})
            ack = await communicator.receive_json_from()
            assert ack["type"] == "ready_ack"
            assert ack["bot_id"] == interview_obj.meetstream_bot_id

            for _ in range(50):
                if mock_greeting_delay.called:
                    break
                await asyncio.sleep(0.01)
            mock_greeting_delay.assert_called_once_with(str(interview_obj.id))

        await sync_to_async(interview_obj.refresh_from_db)()
        assert interview_obj.meetstream_bot_id == "bot_audio_bridge_001"
        assert interview_obj.bot_status == "in_call"
        await communicator.disconnect()

    async def test_connect_joins_group_before_accept_race_protection(self, interview_obj):
        MeetStreamBridgeManager.clear_all()
        from channels.layers import get_channel_layer

        layer = get_channel_layer()
        call_order = []
        orig_group_add = layer.group_add
        orig_accept = MeetStreamControlConsumer.accept

        async def wrapped_group_add(group, channel):
            call_order.append("group_add")
            return await orig_group_add(group, channel)

        async def wrapped_accept(self_consumer, *args, **kwargs):
            call_order.append("accept")
            return await orig_accept(self_consumer, *args, **kwargs)

        path = f"/meetstream/control/{interview_obj.id}/{interview_obj.meetstream_webhook_token}/"
        communicator = WebsocketCommunicator(application, path)
        with patch.object(layer, "group_add", side_effect=wrapped_group_add), \
             patch.object(MeetStreamControlConsumer, "accept", new=wrapped_accept):
            connected, _ = await communicator.connect()

        assert connected is True
        assert call_order == ["group_add", "accept"]
        await communicator.disconnect()

    async def test_connect_rejects_on_redis_group_timeout_and_cleans_up(self, interview_obj):
        MeetStreamBridgeManager.clear_all()
        from channels.layers import get_channel_layer

        layer = get_channel_layer()
        discard_calls = []

        async def hanging_group_add(group, channel):
            await asyncio.sleep(5.0)

        async def tracked_discard(group, channel):
            discard_calls.append((group, channel))

        path = f"/meetstream/control/{interview_obj.id}/{interview_obj.meetstream_webhook_token}/"
        communicator = WebsocketCommunicator(application, path)
        with override_settings(MEETSTREAM_WS_GROUP_JOIN_TIMEOUT=0.05), \
             patch.object(layer, "group_add", side_effect=hanging_group_add), \
             patch.object(layer, "group_discard", side_effect=tracked_discard):
            connected, close_code = await communicator.connect()

        assert connected is False
        assert MeetStreamBridgeManager.get_bridge(str(interview_obj.id)) is None
        assert MeetStreamBridgeManager.get_interview_id_for_bot(interview_obj.meetstream_bot_id) is None
        assert len(discard_calls) >= 1
        assert discard_calls[0][0] == f"meetstream_bridge_{interview_obj.id}"

    async def test_connect_rejects_on_redis_group_exception_and_cleans_up(self, interview_obj):
        MeetStreamBridgeManager.clear_all()
        from channels.layers import get_channel_layer

        layer = get_channel_layer()
        discard_calls = []

        async def failing_group_add(group, channel):
            raise ConnectionError("Simulated Redis outage")

        async def tracked_discard(group, channel):
            discard_calls.append((group, channel))

        path = f"/meetstream/control/{interview_obj.id}/{interview_obj.meetstream_webhook_token}/"
        communicator = WebsocketCommunicator(application, path)
        with patch.object(layer, "group_add", side_effect=failing_group_add), \
             patch.object(layer, "group_discard", side_effect=tracked_discard):
            connected, close_code = await communicator.connect()

        assert connected is False
        assert MeetStreamBridgeManager.get_bridge(str(interview_obj.id)) is None
        assert MeetStreamBridgeManager.get_interview_id_for_bot(interview_obj.meetstream_bot_id) is None
        assert len(discard_calls) >= 1
        assert discard_calls[0][0] == f"meetstream_bridge_{interview_obj.id}"

    async def test_inmeeting_fallback_detects_real_redis_group_registration(self, interview_obj):
        from rest_framework.test import APIClient

        MeetStreamBridgeManager.clear_all()
        interview_obj.status = Interview.STATUS_CALLING
        interview_obj.bot_status = "calling"
        await sync_to_async(interview_obj.save)(update_fields=["status", "bot_status"])

        # 1. Before WS connect: Redis presence must be False
        assert await sync_to_async(TranscriptProcessingService.has_active_websocket_bridge_in_redis)(str(interview_obj.id)) is False

        # 2. Connect real WebsocketCommunicator and send ready handshake (registers into real Redis group + presence)
        path = f"/meetstream/control/{interview_obj.id}/{interview_obj.meetstream_webhook_token}/"
        communicator = WebsocketCommunicator(application, path)
        connected, _ = await communicator.connect()
        assert connected is True
        await communicator.send_json_to({"type": "ready", "bot_id": interview_obj.meetstream_bot_id})
        ack = await communicator.receive_json_from()
        assert ack["type"] == "ready_ack"
        assert await sync_to_async(TranscriptProcessingService.has_active_websocket_bridge_in_redis)(str(interview_obj.id)) is True

        # 3. Simulate InMeeting webhook arriving with Redis presence active (clear in-memory bridge to prove Redis-only!)
        MeetStreamBridgeManager.clear_all()
        client = APIClient()
        url = f"/api/v1/interviews/meetstream/events/{interview_obj.id}/{interview_obj.meetstream_webhook_token}/"

        with patch("interviews.webhook_views.trigger_initial_ai_greeting.delay") as mock_greeting_delay:
            resp = await sync_to_async(client.post)(
                url,
                {
                    "bot_id": interview_obj.meetstream_bot_id,
                    "bot_status": "InMeeting",
                    "event_id": "evt_real_redis_inmeet",
                },
                format="json",
            )
            assert resp.status_code == 200
            assert resp.data["greeting_triggered"] is True
            mock_greeting_delay.assert_called_once_with(str(interview_obj.id))

        # 4. After disconnect: group_discard removes Redis presence cleanly
        await communicator.disconnect()
        assert await sync_to_async(TranscriptProcessingService.has_active_websocket_bridge_in_redis)(str(interview_obj.id)) is False


