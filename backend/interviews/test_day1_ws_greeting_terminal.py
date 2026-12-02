import asyncio
import base64
import json
import struct
import time
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from asgiref.sync import sync_to_async
from channels.layers import get_channel_layer
from channels.testing import WebsocketCommunicator
from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models import User
from candidates.models import Candidate
from config.asgi import application
from evaluations.models import EvaluationResult
from interviews.consumers import MeetStreamBridgeManager, MeetStreamControlConsumer
from interviews.models import Interview, InterviewEvent, InterviewQuestion, TranscriptEntry
from interviews.services.lifecycle_service import InterviewCompletionClassifier
from interviews.services.meetstream_service import TranscriptProcessingService
from interviews.services.ws_presence import (
    _open_redis_client,
    _close_redis_client,
    clear_ws_presence_and_group,
    get_presence_key,
    verify_active_ws_presence,
)
from jobs.models import Job


def _pcm16_silence(samples: int = 4800) -> bytes:
    return struct.pack(f"<{samples}h", *([0] * samples))


@pytest.fixture
def day1_interview(db):
    uid = uuid.uuid4().hex[:8]
    user = User.objects.create_user(
        email=f"day1_recruiter_{uid}@example.com",
        password="TestPassword123!",
        is_active=True,
    )
    candidate = Candidate.objects.create(
        created_by=user,
        full_name="Day One Candidate",
        email=f"day1_cand_{uid}@example.com",
    )
    job = Job.objects.create(
        created_by=user,
        title="Backend Systems Engineer",
        description="Build reliable real-time WebSocket systems.",
    )
    interview = Interview.objects.create(
        created_by=user,
        candidate=candidate,
        job=job,
        status=Interview.STATUS_CALLING,
        bot_status="calling",
        meeting_url=f"https://meet.google.com/day1-{uid[:4]}",
        meetstream_bot_id=f"bot_day1_{uid}",
        meetstream_webhook_token=f"tok_day1_{uid}_secret",
        plan_data={
            "bot_name": "AI Technical Interviewer",
            "introduction": "Welcome to your backend engineering interview. Let us begin.",
        },
    )
    InterviewQuestion.objects.create(
        interview=interview,
        sequence_number=1,
        question_text="Explain how you design idempotent webhook handlers.",
    )
    yield interview
    clear_ws_presence_and_group(str(interview.id))
    MeetStreamBridgeManager.clear_all()


@pytest.mark.django_db(transaction=True)
class TestDay1GreetingAdmissionLifecycle:

    @pytest.mark.asyncio
    async def test_1_greeting_held_during_joining_and_waiting_room_until_inmeeting(self, day1_interview):
        """
        Test 1: WebSocket becomes ready while bot is Joining / InWaitingRoom / Recording-only.
        Assert zero greeting triggers/chunks before InMeeting, then triggers once upon InMeeting.
        """
        path = f"/meetstream/control/{day1_interview.id}/{day1_interview.meetstream_webhook_token}/"
        events_url = f"/api/v1/interviews/meetstream/events/{day1_interview.id}/{day1_interview.meetstream_webhook_token}/"
        client = APIClient()

        comm = WebsocketCommunicator(application, path)
        connected, _ = await comm.connect()
        assert connected is True

        with patch("interviews.tasks.trigger_initial_ai_greeting.delay") as mock_ws_greet, \
             patch("interviews.webhook_views.trigger_initial_ai_greeting.delay") as mock_wh_greet:
            # 1. WebSocket ready arrives before meeting admission
            await comm.send_json_to({"type": "ready", "bot_id": day1_interview.meetstream_bot_id})
            ack = await comm.receive_json_from()
            assert ack["type"] == "ready_ack"
            await asyncio.sleep(0.05)

            mock_ws_greet.assert_not_called()
            mock_wh_greet.assert_not_called()
            assert await comm.receive_nothing(timeout=0.1) is True

            # 2. Joining, InWaitingRoom, and standalone Recording must NOT transmit greeting
            for idx, state_val in enumerate(("Joining", "InWaitingRoom", "Recording"), start=1):
                resp = await sync_to_async(client.post)(
                    events_url,
                    {"bot_id": day1_interview.meetstream_bot_id, "bot_status": state_val, "event_id": f"pre_admit_{idx}"},
                    format="json",
                )
                assert resp.status_code == 200
                assert resp.data["greeting_triggered"] is False

            mock_ws_greet.assert_not_called()
            mock_wh_greet.assert_not_called()

            # 3. Authenticated InMeeting arrives -> triggers greeting exactly once
            resp_admit = await sync_to_async(client.post)(
                events_url,
                {"bot_id": day1_interview.meetstream_bot_id, "bot_status": "InMeeting", "event_id": "evt_admit_1"},
                format="json",
            )
            assert resp_admit.status_code == 200
            assert resp_admit.data["bot_status"] == "in_call"
            assert resp_admit.data["greeting_triggered"] is True
            mock_wh_greet.assert_called_once_with(str(day1_interview.id))

        await comm.disconnect()

    @pytest.mark.asyncio
    async def test_2_admission_before_websocket_readiness_triggers_when_ws_ready(self, day1_interview):
        """
        Test 2: InMeeting arrives first before WebSocket connects / sends ready.
        Assert zero triggers at InMeeting time, then greeting triggers once upon ready handshake.
        """
        events_url = f"/api/v1/interviews/meetstream/events/{day1_interview.id}/{day1_interview.meetstream_webhook_token}/"
        path = f"/meetstream/control/{day1_interview.id}/{day1_interview.meetstream_webhook_token}/"
        client = APIClient()

        with patch("interviews.webhook_views.trigger_initial_ai_greeting.delay") as mock_wh_greet, \
             patch("interviews.tasks.trigger_initial_ai_greeting.delay") as mock_ws_greet:
            # 1. Admission before WebSocket exists
            resp = await sync_to_async(client.post)(
                events_url,
                {"bot_id": day1_interview.meetstream_bot_id, "bot_status": "InMeeting", "event_id": "evt_early_admit"},
                format="json",
            )
            assert resp.status_code == 200
            assert resp.data["bot_status"] == "in_call"
            assert resp.data["greeting_triggered"] is False
            mock_wh_greet.assert_not_called()

            # 2. WebSocket connects and sends ready -> greeting triggered once
            comm = WebsocketCommunicator(application, path)
            connected, _ = await comm.connect()
            assert connected is True

            await comm.send_json_to({"type": "ready", "bot_id": day1_interview.meetstream_bot_id})
            ack = await comm.receive_json_from()
            assert ack["type"] == "ready_ack"

            for _ in range(50):
                if mock_ws_greet.called:
                    break
                await asyncio.sleep(0.01)
            mock_ws_greet.assert_called_once_with(str(day1_interview.id))

            await comm.disconnect()

    @pytest.mark.asyncio
    async def test_3_duplicate_ready_and_inmeeting_events_trigger_single_greeting_and_support_retry(self, day1_interview):
        """
        Test 3: Duplicate ready/connected and InMeeting events (even distinct event_ids) enqueue
        and deliver only one greeting transcript. Also verifies safe retry after transient delivery failure.
        """
        path = f"/meetstream/control/{day1_interview.id}/{day1_interview.meetstream_webhook_token}/"
        events_url = f"/api/v1/interviews/meetstream/events/{day1_interview.id}/{day1_interview.meetstream_webhook_token}/"
        client = APIClient()

        comm = WebsocketCommunicator(application, path)
        connected, _ = await comm.connect()
        assert connected is True

        with patch("interviews.tasks.trigger_initial_ai_greeting.delay") as mock_ws_greet, \
             patch("interviews.webhook_views.trigger_initial_ai_greeting.delay") as mock_wh_greet:
            # Duplicate ready & connected frames
            await comm.send_json_to({"type": "ready", "bot_id": day1_interview.meetstream_bot_id})
            await comm.receive_json_from()
            await comm.send_json_to({"type": "connected", "bot_id": day1_interview.meetstream_bot_id})
            await comm.receive_json_from()

            # First InMeeting claims dispatch once
            r1 = await sync_to_async(client.post)(
                events_url,
                {"bot_id": day1_interview.meetstream_bot_id, "bot_status": "InMeeting", "event_id": "dup_admit_1"},
                format="json",
            )
            assert r1.data["greeting_triggered"] is True
            assert mock_wh_greet.call_count == 1

            # Duplicate InMeeting with same & distinct event_id + extra connected frame must NOT retrigger
            r2 = await sync_to_async(client.post)(
                events_url,
                {"bot_id": day1_interview.meetstream_bot_id, "bot_status": "InMeeting", "event_id": "dup_admit_1"},
                format="json",
            )
            assert r2.data["status"] == "duplicate_ignored"

            r3 = await sync_to_async(client.post)(
                events_url,
                {"bot_id": day1_interview.meetstream_bot_id, "bot_status": "bot.inmeeting", "event_id": "dup_admit_2"},
                format="json",
            )
            assert r3.data["greeting_triggered"] is False
            await comm.send_json_to({"type": "ready", "bot_id": day1_interview.meetstream_bot_id})
            await comm.receive_json_from()
            await asyncio.sleep(0.05)

            assert mock_wh_greet.call_count == 1
            mock_ws_greet.assert_not_called()

        # Simulate greeting worker running when audio delivery transiently fails -> safe retry without duplicate transcript
        mock_tts = MagicMock()
        mock_tts.synthesize.return_value = MagicMock(audio_bytes=_pcm16_silence(4800))

        with patch("integrations.speech.factory.SpeechProviderFactory.get_tts_provider", return_value=mock_tts), \
             patch("interviews.services.meetstream_service.TranscriptProcessingService.stream_tts_audio_to_meet", side_effect=[False, True]) as mock_stream:
            res_fail = await sync_to_async(TranscriptProcessingService.deliver_initial_ai_greeting)(str(day1_interview.id))
            assert res_fail["audio_delivered"] is False
            assert res_fail["retryable"] is True

            # Retry upon reconnect / subsequent ready
            res_retry = await sync_to_async(TranscriptProcessingService.deliver_initial_ai_greeting)(str(day1_interview.id))
            assert res_retry["audio_delivered"] is True
            assert mock_stream.call_count == 2

            # One more call skips idempotently
            res_dup = await sync_to_async(TranscriptProcessingService.deliver_initial_ai_greeting)(str(day1_interview.id))
            assert res_dup["status"] == "skipped"
            assert res_dup["reason"] == "already_claimed"

        ai_count = await sync_to_async(
            TranscriptEntry.objects.filter(interview=day1_interview, speaker=TranscriptEntry.SPEAKER_AI).count
        )()
        assert ai_count == 1
        await comm.disconnect()


@pytest.mark.django_db(transaction=True)
class TestDay1WebSocketLivenessAndCleanup:

    @pytest.mark.asyncio
    async def test_4_active_consumer_presence_refreshes_and_delivers_audio_and_stops_when_idle_capped(self, day1_interview):
        """
        Test 4: Active WS registers Redis presence with short TTL, refreshes while alive,
        allows cross-process group_send audio delivery, and stops refreshing past max idle cap.
        """
        path = f"/meetstream/control/{day1_interview.id}/{day1_interview.meetstream_webhook_token}/"
        presence_key = get_presence_key(str(day1_interview.id))

        with override_settings(
            MEETSTREAM_WS_PRESENCE_TTL_SECONDS=2,
            MEETSTREAM_WS_HEARTBEAT_INTERVAL_SECONDS=0.4,
            MEETSTREAM_WS_MAX_IDLE_REFRESH_SECONDS=10.0,
        ):
            comm = WebsocketCommunicator(application, path)
            connected, _ = await comm.connect()
            assert connected is True

            # Wait briefly across 1+ heartbeat interval to verify presence persists & refreshes
            await asyncio.sleep(0.7)
            assert await sync_to_async(TranscriptProcessingService.has_active_websocket_bridge_in_redis)(str(day1_interview.id)) is True

            client = _open_redis_client()
            try:
                ttl_remaining = client.ttl(presence_key)
                assert ttl_remaining > 0
            finally:
                _close_redis_client(client)

            # Clear in-memory bridge to prove cross-process Channels delivery via Redis works
            bridge = MeetStreamBridgeManager.get_bridge(str(day1_interview.id))
            bridge.bot_id = day1_interview.meetstream_bot_id
            MeetStreamBridgeManager.clear_all()

            delivered = await sync_to_async(TranscriptProcessingService.stream_tts_audio_to_meet)(
                str(day1_interview.id),
                _pcm16_silence(4800),
            )
            assert delivered is True

            msg = await comm.receive_json_from()
            assert msg["command"] == "sendaudio"
            await comm.disconnect()

        # Verify bounded idle horizon prevents endless heartbeat refresh on silent/half-open connections
        with override_settings(
            MEETSTREAM_WS_PRESENCE_TTL_SECONDS=2,
            MEETSTREAM_WS_HEARTBEAT_INTERVAL_SECONDS=0.15,
            MEETSTREAM_WS_MAX_IDLE_REFRESH_SECONDS=0.35,
        ):
            comm_idle = WebsocketCommunicator(application, path)
            conn_idle, _ = await comm_idle.connect()
            assert conn_idle is True
            # Wait beyond idle cap (0.35s) + heartbeat interval without sending any frames
            await asyncio.sleep(0.65)
            assert await sync_to_async(TranscriptProcessingService.has_active_websocket_bridge_in_redis)(str(day1_interview.id)) is False
            await comm_idle.disconnect()

    def test_5_stale_redis_group_without_live_presence_fails_delivery_and_cleans_up(self, day1_interview):
        """
        Test 5: Stale Redis group membership without valid presence key causes delivery failure,
        cleans up stale group entry, and resets stale is_ai_speaking state.
        """
        MeetStreamBridgeManager.clear_all()
        channel_layer = get_channel_layer()
        group_name = f"meetstream_bridge_{day1_interview.id}"

        # Put stale channel directly in Redis group while deleting presence key (expired/dead consumer)
        stale_channel = f"specific.deadconsumer_{uuid.uuid4().hex[:8]}!deadchan"
        asyncio.run(channel_layer.group_add(group_name, stale_channel))

        r_client = _open_redis_client()
        try:
            r_client.delete(get_presence_key(str(day1_interview.id)))
            group_key = channel_layer._group_key(group_name)
            assert r_client.zcard(group_key) >= 1
        finally:
            _close_redis_client(r_client)

        day1_interview.is_ai_speaking = True
        day1_interview.last_turn_processed = 1
        day1_interview.save(update_fields=["is_ai_speaking", "last_turn_processed"])
        pid = TranscriptProcessingService._create_playback_event(day1_interview, 1)

        with patch.object(channel_layer, "group_send", new=AsyncMock()) as mock_group_send:
            delivered = TranscriptProcessingService.stream_tts_audio_to_meet(
                str(day1_interview.id),
                _pcm16_silence(4800),
                playback_id=pid,
                turn_number=1,
            )

        assert delivered is False
        mock_group_send.assert_not_called()

        # Verify stale group cleaned up and speaking/playback reset cleanly
        r_client = _open_redis_client()
        try:
            assert r_client.zcard(channel_layer._group_key(group_name)) == 0
        finally:
            _close_redis_client(r_client)

        day1_interview.refresh_from_db()
        assert day1_interview.is_ai_speaking is False
        pb_evt = InterviewEvent.objects.get(
            interview=day1_interview,
            idempotency_key=f"playback_{day1_interview.id}_{pid}",
        )
        assert pb_evt.processing_status == InterviewEvent.STATUS_FAILED

    @pytest.mark.asyncio
    async def test_6_normal_and_abnormal_disconnect_clean_up_without_terminating_interview(self, day1_interview):
        """
        Test 6: Normal disconnect and abnormal send/group_discard error clean up presence and group
        entries cleanly without setting interview status to failed or completed.
        """
        day1_interview.status = Interview.STATUS_IN_PROGRESS
        day1_interview.bot_status = "in_call"
        await sync_to_async(day1_interview.save)(update_fields=["status", "bot_status"])

        path = f"/meetstream/control/{day1_interview.id}/{day1_interview.meetstream_webhook_token}/"
        channel_layer = get_channel_layer()

        # (a) Normal disconnect
        comm1 = WebsocketCommunicator(application, path)
        assert (await comm1.connect())[0] is True
        assert await sync_to_async(TranscriptProcessingService.has_active_websocket_bridge_in_redis)(str(day1_interview.id)) is True
        await comm1.disconnect()
        assert await sync_to_async(TranscriptProcessingService.has_active_websocket_bridge_in_redis)(str(day1_interview.id)) is False

        await sync_to_async(day1_interview.refresh_from_db)()
        assert day1_interview.status == Interview.STATUS_IN_PROGRESS

        # (b) Abnormal failure during send_audio_chunk + failing channel_layer.group_discard
        comm2 = WebsocketCommunicator(application, path)
        assert (await comm2.connect())[0] is True
        consumer = MeetStreamBridgeManager.get_bridge(str(day1_interview.id))
        assert consumer is not None

        with patch.object(consumer, "send", side_effect=RuntimeError("Simulated abrupt TCP reset")), \
             patch.object(consumer.channel_layer, "group_discard", side_effect=RuntimeError("Discard timeout")):
            ok = await consumer.send_audio_chunk(base64.b64encode(_pcm16_silence(1200)).decode("ascii"))
            assert ok is False

        # Fallback zrem + presence deletion still cleaned Redis cleanly
        r_client = _open_redis_client()
        try:
            assert r_client.get(get_presence_key(str(day1_interview.id))) is None
            assert r_client.zcard(channel_layer._group_key(f"meetstream_bridge_{day1_interview.id}")) == 0
        finally:
            _close_redis_client(r_client)

        await comm2.disconnect()
        await sync_to_async(day1_interview.refresh_from_db)()
        assert day1_interview.status == Interview.STATUS_IN_PROGRESS


@pytest.mark.django_db(transaction=True)
class TestDay1TerminalStateCleanupAndProtection:

    def test_7_terminal_lifecycle_clears_speaking_state_and_is_idempotent(self, day1_interview):
        """
        Test 7: Bot termination clears is_ai_speaking=False, cancels pending playbacks/greetings,
        cleans Redis presence, preserves evaluation logic, and stays idempotent on repeated events.
        """
        day1_interview.status = Interview.STATUS_IN_PROGRESS
        day1_interview.bot_status = "in_call"
        day1_interview.is_ai_speaking = True
        day1_interview.last_turn_processed = 2
        day1_interview.save(update_fields=["status", "bot_status", "is_ai_speaking", "last_turn_processed"])

        pid = TranscriptProcessingService._create_playback_event(day1_interview, 2)
        InterviewEvent.objects.create(
            interview=day1_interview,
            event_type="initial_ai_greeting",
            idempotency_key=f"initial_greeting_{day1_interview.id}",
            processing_status=InterviewEvent.STATUS_PENDING,
            payload={"playback_id": pid},
        )

        # Register simulated Redis group/presence before termination
        channel_layer = get_channel_layer()
        asyncio.run(channel_layer.group_add(f"meetstream_bridge_{day1_interview.id}", "chan_active_term"))
        from interviews.services.ws_presence import register_ws_presence
        register_ws_presence(str(day1_interview.id), "conn_term_1", "chan_active_term", bot_id=day1_interview.meetstream_bot_id)

        client = APIClient()
        url = f"/api/v1/interviews/meetstream/events/{day1_interview.id}/{day1_interview.meetstream_webhook_token}/"

        # 1. Terminal Stopped webhook
        r1 = client.post(
            url,
            {"bot_id": day1_interview.meetstream_bot_id, "bot_status": "Stopped", "event_id": "term_stop_1"},
            format="json",
        )
        assert r1.status_code == 200
        day1_interview.refresh_from_db()
        assert day1_interview.status == Interview.STATUS_FAILED
        assert day1_interview.bot_status == "done"
        assert day1_interview.is_ai_speaking is False

        pb_evt = InterviewEvent.objects.get(interview=day1_interview, idempotency_key=f"playback_{day1_interview.id}_{pid}")
        assert pb_evt.processing_status == InterviewEvent.STATUS_IGNORED
        assert pb_evt.payload["terminal_cancelled"] is True

        greet_evt = InterviewEvent.objects.get(interview=day1_interview, idempotency_key=f"initial_greeting_{day1_interview.id}")
        assert greet_evt.processing_status == InterviewEvent.STATUS_FAILED
        assert EvaluationResult.objects.filter(interview=day1_interview).exists()
        assert verify_active_ws_presence(str(day1_interview.id), channel_layer=channel_layer)["active"] is False

        # 2. Repeated terminal webhook stays idempotent and keeps is_ai_speaking=False
        day1_interview.is_ai_speaking = True
        day1_interview.save(update_fields=["is_ai_speaking"])
        r2 = client.post(
            url,
            {"bot_id": day1_interview.meetstream_bot_id, "bot_status": "Ended", "event_id": "term_stop_2"},
            format="json",
        )
        assert r2.status_code == 200
        day1_interview.refresh_from_db()
        assert day1_interview.is_ai_speaking is False

    @pytest.mark.asyncio
    async def test_8_queued_tasks_and_audio_cannot_reactivate_terminal_interview(self, day1_interview):
        """
        Test 8: Queued greeting, candidate turn, stream_tts_audio_to_meet, and Channels audio events
        cannot re-enable is_ai_speaking or transmit audio after interview terminates.
        """
        cand_entry = await sync_to_async(TranscriptEntry.objects.create)(
            interview=day1_interview,
            sequence_number=1,
            speaker=TranscriptEntry.SPEAKER_CANDIDATE,
            text="Here is my queued candidate answer.",
            timestamp=timezone.now(),
            is_processed=False,
        )

        # Terminate interview cleanly
        await sync_to_async(InterviewCompletionClassifier.reconcile_terminal_status)(
            day1_interview, bot_status="done"
        )
        await sync_to_async(day1_interview.refresh_from_db)()
        assert day1_interview.is_ai_speaking is False

        # 1. Queued greeting task must skip safely
        res_greet = await sync_to_async(TranscriptProcessingService.deliver_initial_ai_greeting)(str(day1_interview.id))
        assert res_greet["status"] == "skipped"
        assert res_greet["reason"] == "interview_terminal"

        # 2. Queued candidate turn task must exit without Nemotron/TTS or speaking reactivation
        with patch("interviews.services.dialogue_service.NemotronDialogueService.generate_dialogue_turn") as mock_llm, \
             patch("integrations.speech.factory.SpeechProviderFactory.get_tts_provider") as mock_tts:
            turn_out = await sync_to_async(TranscriptProcessingService.process_candidate_turn)(
                str(day1_interview.id), cand_entry.id
            )
        assert turn_out is None
        mock_llm.assert_not_called()
        mock_tts.assert_not_called()

        # 3. Direct stream_tts_audio_to_meet must reject delivery
        streamed = await sync_to_async(TranscriptProcessingService.stream_tts_audio_to_meet)(
            str(day1_interview.id),
            _pcm16_silence(4800),
        )
        assert streamed is False

        # 4. Pre-queued meetstream.audio.stream event on consumer suppresses playback cleanly
        consumer = MeetStreamControlConsumer()
        consumer.interview_id = str(day1_interview.id)
        consumer.bot_id = day1_interview.meetstream_bot_id
        chunk_b64 = base64.b64encode(_pcm16_silence(2400)).decode("ascii")

        with patch.object(consumer, "send_audio_chunk", new=AsyncMock(return_value=True)) as mock_send_chunk:
            await consumer.meetstream_audio_stream({
                "type": "meetstream.audio.stream",
                "chunks": [chunk_b64],
                "chunk_durations": [0.25],
                "turn_number": 2,
            })
            if consumer._playback_task:
                await consumer._playback_task
            mock_send_chunk.assert_not_called()

        await sync_to_async(day1_interview.refresh_from_db)()
        assert day1_interview.is_ai_speaking is False
