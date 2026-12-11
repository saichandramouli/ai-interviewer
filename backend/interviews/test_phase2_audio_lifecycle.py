import asyncio
import base64
import json
import struct
import uuid
import pytest
from unittest.mock import MagicMock, AsyncMock, patch
from asgiref.sync import sync_to_async
from django.test import override_settings
from django.utils import timezone
from channels.testing import WebsocketCommunicator

from accounts.models import User
from candidates.models import Candidate
from jobs.models import Job
from interviews.models import Interview, InterviewQuestion, InterviewEvent, TranscriptEntry
from interviews.consumers import (
    MeetStreamControlConsumer,
    MeetStreamBridgeManager,
    pcm16_duration_seconds,
    base64_pcm16_duration_seconds,
    AUDIO_PACING_FACTOR,
)
from interviews.services.audio_converter import chunk_pcm16_audio
from interviews.services.meetstream_service import TranscriptProcessingService
from config.asgi import application


def generate_pcm16_bytes(num_bytes: int) -> bytes:
    samples = num_bytes // 2
    return struct.pack(f"<{samples}h", *[(i % 2000) for i in range(samples)])


def generate_wav_bytes(num_bytes: int, sample_rate: int = 48000) -> bytes:
    import io, wave
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(generate_pcm16_bytes(num_bytes))
    return buf.getvalue()


@pytest.fixture
def interview_fixture(db):
    user = User.objects.create_user(
        email=f"p2_recruiter_{uuid.uuid4().hex[:6]}@people-prime.com",
        password="TestPassword123!",
        is_active=True,
    )
    candidate = Candidate.objects.create(
        created_by=user,
        full_name="Test Candidate",
        email=f"p2_cand_{uuid.uuid4().hex[:6]}@example.com",
    )
    job = Job.objects.create(
        created_by=user,
        title="Backend Engineer",
        description="Build reliable voice services.",
    )
    interview = Interview.objects.create(
        created_by=user,
        candidate=candidate,
        job=job,
        status=Interview.STATUS_IN_PROGRESS,
        meeting_url="https://meet.google.com/abc-defg-hij",
        meetstream_bot_id="bot_phase2_001",
        meetstream_webhook_token="tok_phase2_secret_001",
        plan_data={"bot_name": "AI Technical Interviewer", "introduction": "Welcome to the interview."},
    )
    InterviewQuestion.objects.create(
        interview=interview,
        sequence_number=1,
        question_text="Describe database transactions.",
    )
    return interview


# =============================================================================
# 1. AUDIO PACING TESTS
# =============================================================================

@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
class TestAudioPacing:

    async def test_pcm16_duration_calculations(self):
        # 48,000 Hz * 1 ch * 2 bytes = 96,000 bytes/sec
        assert pcm16_duration_seconds(24000) == pytest.approx(0.250)
        assert pcm16_duration_seconds(14400) == pytest.approx(0.150)

        b64_250 = base64.b64encode(generate_pcm16_bytes(24000)).decode("ascii")
        b64_150 = base64.b64encode(generate_pcm16_bytes(14400)).decode("ascii")
        assert base64_pcm16_duration_seconds(b64_250) == pytest.approx(0.250)
        assert base64_pcm16_duration_seconds(b64_150) == pytest.approx(0.150)

    async def test_deadline_based_pacing_full_and_partial_chunks_no_final_sleep(self, interview_fixture):
        """
        Verifies:
        - Two 250ms full chunks + one 150ms final partial chunk.
        - Paced at AUDIO_PACING_FACTOR (0.80) using monotonic deadlines (200ms, 200ms).
        - No sleep after the final 150ms partial chunk.
        - Exact ordering preserved.
        """
        consumer = MeetStreamControlConsumer()
        consumer.interview_id = str(interview_fixture.id)
        consumer.bot_id = interview_fixture.meetstream_bot_id

        sent_payloads = []
        fake_now = [100.0]

        async def fake_send_audio(b64_chunk):
            sent_payloads.append((fake_now[0], len(base64.b64decode(b64_chunk))))
            fake_now[0] += 0.005  # Simulate 5ms send overhead per chunk
            return True

        waits_recorded = []

        async def fake_wait_for(coro, timeout):
            waits_recorded.append(timeout)
            fake_now[0] += timeout
            # Close unawaited coroutine cleanly to avoid RuntimeWarning
            coro.close()
            raise asyncio.TimeoutError()

        fake_loop = MagicMock()
        fake_loop.time.side_effect = lambda: fake_now[0]

        chunk_1 = base64.b64encode(generate_pcm16_bytes(24000)).decode("ascii")
        chunk_2 = base64.b64encode(generate_pcm16_bytes(24000)).decode("ascii")
        chunk_3 = base64.b64encode(generate_pcm16_bytes(14400)).decode("ascii")
        durations = [0.250, 0.250, 0.150]

        with override_settings(MEETSTREAM_AUDIO_PACING_FACTOR=0.80), \
             patch.object(consumer, "send_audio_chunk", side_effect=fake_send_audio), \
             patch.object(consumer, "_monotonic_time", side_effect=lambda: fake_now[0]), \
             patch("interviews.consumers.asyncio.wait_for", side_effect=fake_wait_for):
            res = await consumer.stream_audio_chunks(
                [chunk_1, chunk_2, chunk_3],
                chunk_durations=durations,
            )

        assert res["delivered"] == 3
        assert res["interrupted"] is False
        assert res["failed"] is False
        assert consumer.playback_state == "COMPLETED"

        # Deadlines: chunk 0 @ 100.000, chunk 1 @ 100.200 (waited 0.195 due to 5ms send time), chunk 2 @ 100.400 (waited 0.195)
        assert [s[1] for s in sent_payloads] == [24000, 24000, 14400]
        assert sent_payloads[0][0] == pytest.approx(100.000)
        assert sent_payloads[1][0] == pytest.approx(100.200)
        assert sent_payloads[2][0] == pytest.approx(100.400)
        # Only 2 waits (no sleep after final partial chunk!)
        assert len(waits_recorded) == 2
        assert waits_recorded == [pytest.approx(0.195), pytest.approx(0.195)]

    async def test_no_double_pacing_through_stream_tts_audio_to_meet(self, interview_fixture):
        """
        Ensures stream_tts_audio_to_meet broadcasts once via group_send with precomputed chunk_durations
        and does not pace inside Celery before queueing.
        """
        pcm_48k = generate_wav_bytes(48000)  # 2x 24,000-byte (250ms) chunks in valid WAV
        mock_channel_layer = MagicMock()
        mock_channel_layer.groups = {f"meetstream_bridge_{interview_fixture.id}": ["chan1"]}
        mock_channel_layer.group_send = AsyncMock()

        MeetStreamBridgeManager.clear_all()
        with patch("channels.layers.get_channel_layer", return_value=mock_channel_layer):
            accepted = await asyncio.to_thread(
                TranscriptProcessingService.stream_tts_audio_to_meet,
                str(interview_fixture.id),
                pcm_48k,
            )

        assert accepted is True
        mock_channel_layer.group_send.assert_called_once()
        event_payload = mock_channel_layer.group_send.call_args.args[1]
        assert event_payload["type"] == "meetstream.audio.stream"
        assert len(event_payload["chunks"]) == 2
        assert event_payload["chunk_durations"] == [pytest.approx(0.25), pytest.approx(0.25)]

    async def test_interruption_during_pacing_wakes_immediately_and_stops(self, interview_fixture):
        consumer = MeetStreamControlConsumer()
        consumer.interview_id = str(interview_fixture.id)
        consumer.bot_id = interview_fixture.meetstream_bot_id
        consumer.send = AsyncMock()

        sent_indices = []
        first_chunk_sent = asyncio.Event()

        async def record_chunk(b64_chunk):
            sent_indices.append(len(sent_indices))
            first_chunk_sent.set()
            return True

        chunk = base64.b64encode(generate_pcm16_bytes(24000)).decode("ascii")
        with patch.object(consumer, "send_audio_chunk", side_effect=record_chunk):
            task = asyncio.create_task(
                consumer.stream_audio_chunks([chunk, chunk, chunk], chunk_durations=[0.5, 0.5, 0.5])
            )
            try:
                await asyncio.wait_for(first_chunk_sent.wait(), timeout=5.0)
                await consumer.interrupt_playback()
                res = await asyncio.wait_for(task, timeout=5.0)
            finally:
                if not task.done():
                    task.cancel()
                    try:
                        await task
                    except asyncio.CancelledError:
                        pass

        assert res["delivered"] == 1
        assert res["interrupted"] is True
        assert consumer.playback_state == "INTERRUPTED"

    async def test_cancellation_during_pacing_clears_speaking_state(self, interview_fixture):
        interview_fixture.is_ai_speaking = True
        interview_fixture.last_turn_processed = 1
        await asyncio.to_thread(interview_fixture.save, update_fields=["is_ai_speaking", "last_turn_processed"])

        playback_id = await asyncio.to_thread(
            TranscriptProcessingService._create_playback_event, interview_fixture, 1
        )

        consumer = MeetStreamControlConsumer()
        consumer.interview_id = str(interview_fixture.id)
        consumer.bot_id = interview_fixture.meetstream_bot_id

        chunk = base64.b64encode(generate_pcm16_bytes(24000)).decode("ascii")
        with patch.object(consumer, "send_audio_chunk", new=AsyncMock(return_value=True)):
            task = asyncio.create_task(
                consumer.stream_audio_chunks(
                    [chunk, chunk],
                    chunk_durations=[1.0, 1.0],
                    playback_id=playback_id,
                    turn_number=1,
                )
            )
            await asyncio.sleep(0.02)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

        await asyncio.to_thread(interview_fixture.refresh_from_db)
        assert interview_fixture.is_ai_speaking is False


# =============================================================================
# 2. PLAYBACK LIFECYCLE TESTS
# =============================================================================

@pytest.mark.django_db
class TestPlaybackLifecycle:

    def test_speaking_state_remains_active_after_redis_queue_acceptance(self, interview_fixture):
        """
        Ensures is_ai_speaking stays True after Celery finishes group_send(),
        and is only cleared when Daphne consumer finalizes transmission.
        """
        interview_fixture.status = Interview.STATUS_SCHEDULED
        interview_fixture.save(update_fields=["status"])

        mock_tts = MagicMock()
        mock_tts.synthesize.return_value = MagicMock(audio_bytes=generate_wav_bytes(24000))

        mock_channel_layer = MagicMock()
        mock_channel_layer.groups = {f"meetstream_bridge_{interview_fixture.id}": ["chan1"]}
        mock_channel_layer.group_send = AsyncMock()

        MeetStreamBridgeManager.clear_all()
        with patch("integrations.speech.factory.SpeechProviderFactory.get_tts_provider", return_value=mock_tts), \
             patch("channels.layers.get_channel_layer", return_value=mock_channel_layer):
            res = TranscriptProcessingService.deliver_initial_ai_greeting(str(interview_fixture.id))

        assert res["status"] == "delivered"
        assert res["audio_delivered"] is True
        assert res["audio_queued_in_redis"] is True

        interview_fixture.refresh_from_db()
        # MUST remain True while Daphne streams asynchronously
        assert interview_fixture.is_ai_speaking is True

        playback_id = res["playback_id"]
        evt = InterviewEvent.objects.get(
            interview=interview_fixture,
            idempotency_key=f"playback_{interview_fixture.id}_{playback_id}",
        )
        assert evt.processing_status == InterviewEvent.STATUS_PENDING
        assert evt.payload["stage"] == "queued_in_redis"

        # Now finalize as Daphne consumer finishes sending chunks
        TranscriptProcessingService.finalize_playback_lifecycle(
            interview_id=str(interview_fixture.id),
            playback_id=playback_id,
            turn_number=1,
            chunks_transmitted=1,
            total_chunks=1,
        )
        interview_fixture.refresh_from_db()
        assert interview_fixture.is_ai_speaking is False

        evt.refresh_from_db()
        assert evt.processing_status == InterviewEvent.STATUS_PROCESSED
        assert evt.payload["stage"] == "chunks_transmitted"
        assert evt.payload["playback_confirmed"] is False

    def test_duplicate_and_stale_turn_completion_protection(self, interview_fixture):
        # Simulate Turn 1 completed earlier, and Turn 2 is now actively speaking
        pid_1 = TranscriptProcessingService._create_playback_event(interview_fixture, 1)
        pid_2 = TranscriptProcessingService._create_playback_event(interview_fixture, 2)
        interview_fixture.is_ai_speaking = True
        interview_fixture.last_turn_processed = 2
        interview_fixture.save(update_fields=["is_ai_speaking", "last_turn_processed"])

        # Stale Turn 1 completes late -> must NOT clear Turn 2's is_ai_speaking
        TranscriptProcessingService.finalize_playback_lifecycle(
            interview_id=str(interview_fixture.id),
            playback_id=pid_1,
            turn_number=1,
            chunks_transmitted=5,
            total_chunks=5,
        )
        interview_fixture.refresh_from_db()
        assert interview_fixture.is_ai_speaking is True

        # Turn 2 completes -> clears is_ai_speaking
        TranscriptProcessingService.finalize_playback_lifecycle(
            interview_id=str(interview_fixture.id),
            playback_id=pid_2,
            turn_number=2,
            chunks_transmitted=4,
            total_chunks=4,
        )
        interview_fixture.refresh_from_db()
        assert interview_fixture.is_ai_speaking is False

        # Duplicate Turn 2 completion -> idempotent no-op
        interview_fixture.is_ai_speaking = True
        interview_fixture.save(update_fields=["is_ai_speaking"])
        TranscriptProcessingService.finalize_playback_lifecycle(
            interview_id=str(interview_fixture.id),
            playback_id=pid_2,
            turn_number=2,
            chunks_transmitted=4,
            total_chunks=4,
        )
        interview_fixture.refresh_from_db()
        assert interview_fixture.is_ai_speaking is True  # untouched by duplicate terminal event

    def test_untracked_and_missing_turn_stale_playback_protection(self, interview_fixture):
        """
        Ensures untracked (playback_id=None, turn_number=None) and stale playback completions
        never clobber is_ai_speaking while a tracked playback turn is pending/newer,
        while untracked calls without tracked playbacks still release is_ai_speaking.
        """
        # 1. Pure untracked call (no tracked events) clears speaking flag cleanly
        interview_fixture.is_ai_speaking = True
        interview_fixture.save(update_fields=["is_ai_speaking"])
        TranscriptProcessingService.finalize_playback_lifecycle(
            interview_id=str(interview_fixture.id),
            playback_id=None,
            turn_number=None,
            chunks_transmitted=2,
            total_chunks=2,
        )
        interview_fixture.refresh_from_db()
        assert interview_fixture.is_ai_speaking is False

        # 2. Active tracked Turn 2 + stale/untracked completion must preserve is_ai_speaking=True
        pid_stale = TranscriptProcessingService._create_playback_event(interview_fixture, 2)
        pid_latest = TranscriptProcessingService._create_playback_event(interview_fixture, 2)
        interview_fixture.is_ai_speaking = True
        interview_fixture.last_turn_processed = 2
        interview_fixture.save(update_fields=["is_ai_speaking", "last_turn_processed"])

        # Untracked completion arriving after tracked turn starts
        TranscriptProcessingService.finalize_playback_lifecycle(
            interview_id=str(interview_fixture.id),
            playback_id=None,
            turn_number=None,
            chunks_transmitted=2,
            total_chunks=2,
        )
        interview_fixture.refresh_from_db()
        assert interview_fixture.is_ai_speaking is True

        # Older playback finalizing even with turn_number=None must NOT clear newer pid_latest
        TranscriptProcessingService.finalize_playback_lifecycle(
            interview_id=str(interview_fixture.id),
            playback_id=pid_stale,
            turn_number=None,
            chunks_transmitted=3,
            total_chunks=3,
        )
        interview_fixture.refresh_from_db()
        assert interview_fixture.is_ai_speaking is True

        # Latest tracked playback clears speaking flag
        TranscriptProcessingService.finalize_playback_lifecycle(
            interview_id=str(interview_fixture.id),
            playback_id=pid_latest,
            turn_number=2,
            chunks_transmitted=4,
            total_chunks=4,
        )
        interview_fixture.refresh_from_db()
        assert interview_fixture.is_ai_speaking is False


# =============================================================================
# 3. BARGE-IN & INTERRUPTION RACE-CONDITION TESTS
# =============================================================================

@pytest.mark.django_db(transaction=True)
class TestBargeInAndInterruptions:

    def test_candidate_webhook_during_active_playback_triggers_interruption(self, client, interview_fixture):
        interview_fixture.is_ai_speaking = True
        interview_fixture.last_turn_processed = 1
        interview_fixture.save(update_fields=["is_ai_speaking", "last_turn_processed"])
        pid = TranscriptProcessingService._create_playback_event(interview_fixture, 1)

        mock_channel_layer = MagicMock()
        mock_channel_layer.group_send = AsyncMock()
        MeetStreamBridgeManager.clear_all()

        url = f"/api/v1/interviews/meetstream/transcript/{interview_fixture.id}/{interview_fixture.meetstream_webhook_token}/"
        payload = {
            "bot_id": interview_fixture.meetstream_bot_id,
            "speakerName": "Test Candidate",
            "speakerId": "cand_1",
            "transcript": "Wait, let me clarify that.",
            "end_of_turn": False,
        }

        with patch("channels.layers.get_channel_layer", return_value=mock_channel_layer):
            resp = client.post(url, data=payload, content_type="application/json")
            assert resp.status_code == 200

            # Duplicate interruption call should be idempotent
            dup_res = TranscriptProcessingService.handle_candidate_interruption(str(interview_fixture.id))
            assert dup_res["status"] == "ignored"

        mock_channel_layer.group_send.assert_called_once()
        evt_sent = mock_channel_layer.group_send.call_args.args[1]
        assert evt_sent["type"] == "meetstream.audio.interrupt"
        assert evt_sent["playback_id"] == pid

        interview_fixture.refresh_from_db()
        assert interview_fixture.is_ai_speaking is False

    @pytest.mark.asyncio
    async def test_stale_audio_event_cannot_restart_after_pre_interruption(self, interview_fixture):
        consumer = MeetStreamControlConsumer()
        consumer.interview_id = str(interview_fixture.id)
        consumer.bot_id = interview_fixture.meetstream_bot_id
        consumer.send = AsyncMock()

        pid = await sync_to_async(
            TranscriptProcessingService._create_playback_event, thread_sensitive=True
        )(interview_fixture, 1)
        # Interrupt arrives BEFORE meetstream.audio.stream is dispatched
        await consumer.meetstream_audio_interrupt({"type": "meetstream.audio.interrupt", "playback_id": pid})

        chunk = base64.b64encode(generate_pcm16_bytes(24000)).decode("ascii")
        with patch.object(consumer, "send_audio_chunk", new=AsyncMock(return_value=True)) as mock_send_chunk:
            await consumer.meetstream_audio_stream({
                "type": "meetstream.audio.stream",
                "chunks": [chunk, chunk],
                "chunk_durations": [0.25, 0.25],
                "playback_id": pid,
                "turn_number": 1,
            })
            if consumer._playback_task:
                await consumer._playback_task

            mock_send_chunk.assert_not_called()


# =============================================================================
# 4. MEETSTREAM COMMAND ACKNOWLEDGEMENT TESTS
# =============================================================================

@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
class TestMeetStreamAcknowledgements:

    async def test_acknowledgement_statuses_and_malformed_handling(self, interview_fixture):
        consumer = MeetStreamControlConsumer()
        consumer.interview_id = str(interview_fixture.id)
        consumer.bot_id = "bot_phase2_001"
        consumer.send = AsyncMock()

        # 1. Documented sendaudio sent status
        await consumer.receive(text_data=json.dumps({
            "command": "sendaudio",
            "bot_id": "bot_phase2_001",
            "status": "sent",
        }))
        assert consumer.acked_sent_count == 1
        assert consumer.last_ack_status == "sent"

        # 2. Documented sendaudio failed status
        await consumer.receive(text_data=json.dumps({
            "command": "sendaudio",
            "bot_id": "bot_phase2_001",
            "status": "failed",
        }))
        assert consumer.acked_failed_count == 1
        assert consumer.last_ack_status == "failed"

        # 3. Documented interrupt cleared status
        await consumer.receive(text_data=json.dumps({
            "command": "interrupt",
            "status": "cleared",
        }))
        assert consumer.last_interrupt_ack_status == "cleared"

        # 4. Unknown status does not crash
        await consumer.receive(text_data=json.dumps({
            "command": "sendaudio",
            "bot_id": "bot_phase2_001",
            "status": "custom_unknown_status",
        }))
        assert consumer.last_ack_status == "custom_unknown_status"

        # 5. Wrong bot_id is ignored
        await consumer.receive(text_data=json.dumps({
            "command": "sendaudio",
            "bot_id": "bot_WRONG_999",
            "status": "sent",
        }))
        assert consumer.acked_sent_count == 1  # unchanged!

        # 6. Malformed JSON and non-dict JSON do not crash
        await consumer.receive(text_data="{not valid json")
        await consumer.receive(text_data=json.dumps(["unexpected", "list"]))

    async def test_disconnect_unregisters_bridge_before_async_group_discard(self, interview_fixture):
        """
        Ensures disconnect() immediately unregisters the bridge consumer before
        async finalization or channel_layer.group_discard awaits.
        """
        MeetStreamBridgeManager.clear_all()
        consumer = MeetStreamControlConsumer()
        consumer.interview_id = str(interview_fixture.id)
        consumer.bot_id = interview_fixture.meetstream_bot_id
        consumer.group_name = f"meetstream_bridge_{interview_fixture.id}"
        consumer.channel_name = "test_channel_1"
        MeetStreamBridgeManager.register(consumer.interview_id, consumer.bot_id, consumer)

        observed_registered_during_discard = []

        async def slow_group_discard(group_name, channel_name):
            observed_registered_during_discard.append(
                MeetStreamBridgeManager.get_bridge(consumer.interview_id)
            )

        mock_layer = MagicMock()
        mock_layer.group_discard = slow_group_discard
        consumer.channel_layer = mock_layer

        await consumer.disconnect(1000)
        assert observed_registered_during_discard == [None]
        assert MeetStreamBridgeManager.get_bridge(consumer.interview_id) is None
