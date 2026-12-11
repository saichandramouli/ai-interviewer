import asyncio
import base64
import json
import struct
import time
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from asgiref.sync import sync_to_async
from channels.testing import WebsocketCommunicator
from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models import User
from candidates.models import Candidate
from config.asgi import application
from integrations.speech.tts.chatterbox import NVIDIAChatterboxTTSProvider
from interviews.consumers import MeetStreamBridgeManager, MeetStreamControlConsumer, get_audio_pacing_factor
from interviews.models import Interview, InterviewEvent, InterviewQuestion, TranscriptEntry
from interviews.services.audio_converter import chunk_pcm16_audio, wav_to_pcm16le_48k
from interviews.services.dialogue_service import DialogueTurnResponse
from interviews.services.meetstream_service import TranscriptProcessingService, TurnDeferredError
from interviews.services.turn_lock import InterviewTurnLock, TurnLockUnavailableError
from interviews.services.ws_presence import clear_ws_presence_and_group
from jobs.models import Job


def _pcm16_ramp(num_samples: int, offset: int = 0) -> bytes:
    samples = [((i + offset) % 30000) - 15000 for i in range(num_samples)]
    return struct.pack(f"<{num_samples}h", *samples)


def _wav_from_pcm16(pcm_bytes: bytes, sample_rate: int = 48000) -> bytes:
    import io, wave
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm_bytes)
    return buf.getvalue()


@pytest.fixture
def day4_interview(db):
    uid = uuid.uuid4().hex[:8]
    user = User.objects.create_user(
        email=f"day4_recruiter_{uid}@example.com",
        password="TestPassword123!",
        is_active=True,
    )
    candidate = Candidate.objects.create(
        created_by=user,
        full_name="Day Four Candidate",
        email=f"day4_cand_{uid}@example.com",
    )
    job = Job.objects.create(
        created_by=user,
        title="Staff Python Engineer",
        description="End-to-end audio and interview orchestration.",
    )
    interview = Interview.objects.create(
        created_by=user,
        candidate=candidate,
        job=job,
        status=Interview.STATUS_CALLING,
        bot_status="calling",
        meeting_url=f"https://meet.google.com/day4-{uid[:4]}",
        meetstream_bot_id=f"bot_day4_{uid}",
        meetstream_webhook_token=f"tok_day4_{uid}_secret",
        plan_data={
            "bot_name": "AI Technical Interviewer",
            "introduction": "Hello Day Four Candidate, welcome to your interview. Let us begin with question one.",
            "closing_statement": "Thank you for your time today. That concludes our technical interview.",
        },
    )
    InterviewQuestion.objects.create(interview=interview, sequence_number=1, question_text="Explain Python GIL.")
    InterviewQuestion.objects.create(interview=interview, sequence_number=2, question_text="Explain Redis persistence.")
    InterviewQuestion.objects.create(interview=interview, sequence_number=3, question_text="Explain webhook idempotency.")
    yield interview
    clear_ws_presence_and_group(str(interview.id))
    MeetStreamBridgeManager.clear_all()


@pytest.mark.django_db(transaction=True)
class TestDay4AudioPipelinePacingAndAck:

    @pytest.mark.asyncio
    async def test_audio_pipeline_sample_integrity_chunk_boundaries_and_frame_format(self, day4_interview):
        """
        Task A: Verifies Chatterbox multi-segment 48kHz PCM16LE -> WAV concat ->
        wav_to_pcm16le_48k -> chunk_pcm16_audio -> WebSocket sendaudio preserves
        exact samples, 24000-byte chunks + final partial chunk, and wire metadata.
        """
        seg1_pcm = _pcm16_ramp(14000, offset=0)     # 28,000 bytes
        seg2_pcm = _pcm16_ramp(16000, offset=14000) # 32,000 bytes -> total 60,000 bytes (2x 24,000 + 12,000 partial)
        expected_pcm = seg1_pcm + seg2_pcm

        provider = NVIDIAChatterboxTTSProvider(api_key="dummy-key")
        with patch("riva.client.Auth"), patch("riva.client.SpeechSynthesisService") as mock_svc_cls:
            mock_client = MagicMock()
            mock_client.synthesize.side_effect = [
                MagicMock(audio=seg1_pcm),
                MagicMock(audio=seg2_pcm),
            ]
            mock_svc_cls.return_value = mock_client
            long_text = ("Segment one explains distributed audio pipelines. " * 11) + ("Segment two validates framing. " * 10)
            tts_result = provider.synthesize(long_text)

        assert tts_result.sample_rate == 48000
        pcm_out = wav_to_pcm16le_48k(tts_result.audio_bytes)
        assert pcm_out == expected_pcm

        chunks = chunk_pcm16_audio(pcm_out, chunk_duration_ms=250)
        assert [len(c) for c in chunks] == [24000, 24000, 12000]

        path = f"/meetstream/control/{day4_interview.id}/{day4_interview.meetstream_webhook_token}/"
        comm = WebsocketCommunicator(application, path)
        assert (await comm.connect())[0] is True

        bridge = MeetStreamBridgeManager.get_bridge(str(day4_interview.id))
        bridge.bot_id = day4_interview.meetstream_bot_id
        # Deliver via real consumer bridge
        ok = await sync_to_async(TranscriptProcessingService.stream_tts_audio_to_meet)(
            str(day4_interview.id),
            tts_result.audio_bytes,
        )
        assert ok is True

        reassembled = bytearray()
        for expected_len in (24000, 24000, 12000):
            frame = await comm.receive_json_from()
            assert frame["command"] == "sendaudio"
            assert frame["sample_rate"] == 48000
            assert frame["encoding"] == "pcm16"
            assert frame["channels"] == 1
            assert frame["endianness"] == "little"
            decoded = base64.b64decode(frame["audiochunk"])
            assert len(decoded) == expected_len
            reassembled.extend(decoded)

        assert bytes(reassembled) == expected_pcm
        await comm.disconnect()

    @pytest.mark.asyncio
    async def test_offline_pacing_evaluation_at_0_95_and_interruption(self, day4_interview):
        """
        Task B: Offline synthetic pacing test verifying configurable 0.95 pacing factor,
        ordering, no final sleep, and clean interruption wakeup.
        """
        consumer = MeetStreamControlConsumer()
        consumer.interview_id = str(day4_interview.id)
        consumer.bot_id = day4_interview.meetstream_bot_id

        fake_now = [10.0]
        sent_times = []
        waits = []

        async def fake_send_chunk(b64_chunk):
            sent_times.append(fake_now[0])
            fake_now[0] += 0.002
            return True

        async def fake_wait_for(coro, timeout):
            waits.append(timeout)
            fake_now[0] += timeout
            coro.close()
            raise asyncio.TimeoutError()

        c_full = base64.b64encode(_pcm16_ramp(12000)).decode("ascii")  # 0.250s
        c_part = base64.b64encode(_pcm16_ramp(7200)).decode("ascii")   # 0.150s

        with override_settings(MEETSTREAM_AUDIO_PACING_FACTOR=0.95), \
             patch.object(consumer, "send_audio_chunk", side_effect=fake_send_chunk), \
             patch.object(consumer, "_monotonic_time", side_effect=lambda: fake_now[0]), \
             patch("interviews.consumers.asyncio.wait_for", side_effect=fake_wait_for):
            assert get_audio_pacing_factor() == pytest.approx(0.95)
            res = await consumer.stream_audio_chunks([c_full, c_full, c_part], chunk_durations=[0.25, 0.25, 0.15])

        assert res == {"delivered": 3, "total": 3, "interrupted": False, "failed": False}
        # 0.25 * 0.95 = 0.2375s minus 2ms send overhead = 0.2355s per wait, zero sleep after c_part
        assert waits == [pytest.approx(0.2355), pytest.approx(0.2355)]

    @pytest.mark.asyncio
    async def test_vendor_ack_telemetry_persists_without_falsely_claiming_playback_confirmed(self, day4_interview):
        """
        Task C: sendaudio 'sent'/'failed' and interrupt 'cleared' persist telemetry on the
        active playback event while playback_confirmed stays strictly False.
        """
        pid = await sync_to_async(TranscriptProcessingService._create_playback_event)(day4_interview, 1)
        consumer = MeetStreamControlConsumer()
        consumer.interview_id = str(day4_interview.id)
        consumer.bot_id = day4_interview.meetstream_bot_id
        consumer._active_playback_id = pid
        consumer._register_playback_tracker(pid, 1)

        await consumer.receive(text_data=json.dumps({"command": "sendaudio", "bot_id": consumer.bot_id, "playback_id": pid, "status": "sent"}))
        await consumer.receive(text_data=json.dumps({"command": "sendaudio", "bot_id": consumer.bot_id, "playback_id": pid, "status": "failed"}))

        evt = await sync_to_async(InterviewEvent.objects.get)(
            interview=day4_interview,
            idempotency_key=f"playback_{day4_interview.id}_{pid}",
        )
        assert evt.payload["vendor_ack_sent_count"] == 1
        assert evt.payload["vendor_ack_failed_count"] == 1
        assert evt.payload["last_vendor_ack_status"] == "failed"
        assert evt.payload["playback_confirmed"] is False


@pytest.mark.django_db(transaction=True)
class TestDay4DistributedLockSafetyAudit:

    def test_redis_unavailable_refuses_silent_local_lock_and_defers_safely_then_reconnects(self, day4_interview):
        """
        Task D: When Redis is unavailable and require_redis=True (default), InterviewTurnLock
        raises TurnLockUnavailableError (never silently claims cross-process safety),
        process_candidate_turn(..., defer_if_busy=True) raises TurnDeferredError for retry,
        and temporary Redis outage recovery succeeds once Redis returns.
        """
        cand = TranscriptProcessingService.ingest_transcript_event(
            interview=day4_interview,
            bot_id=day4_interview.meetstream_bot_id,
            transcript_text="Testing Redis lock outage handling.",
            speaker_name="Day Four Candidate",
        )

        with patch("interviews.services.turn_lock._open_redis", side_effect=ConnectionError("Redis offline")):
            lock = InterviewTurnLock(str(day4_interview.id))
            with pytest.raises(TurnLockUnavailableError):
                lock.acquire()
            assert lock.lock_mode == "redis_unavailable"

            with pytest.raises(TurnDeferredError):
                TranscriptProcessingService.process_candidate_turn(
                    str(day4_interview.id),
                    cand.id,
                    defer_if_busy=True,
                )

            # Explicit opt-out require_redis=False labels lock_mode clearly
            local_lock = InterviewTurnLock(str(day4_interview.id), require_redis=False)
            assert local_lock.acquire() is True
            assert local_lock.lock_mode == "local_thread_only"
            local_lock.release()

        # Temporary failure resolved -> distributed Redis lock succeeds cleanly
        recovered_lock = InterviewTurnLock(str(day4_interview.id))
        assert recovered_lock.acquire() is True
        assert recovered_lock.lock_mode == "redis_distributed"
        assert recovered_lock.is_owned() is True
        assert recovered_lock.release() is True

    def test_lease_renewal_keeps_valid_long_task_locked_beyond_initial_ttl(self, day4_interview):
        """
        Task D: Lease renewal extends the Redis TTL while a valid task is running,
        preventing premature expiry without allowing another worker to steal the lock.
        """
        lock_holder = InterviewTurnLock(str(day4_interview.id), ttl_seconds=1)
        assert lock_holder.acquire() is True
        lock_holder.start_renewal(interval_seconds=0.3)
        try:
            # Sleep longer than initial 1s TTL -> renewal keeps ownership alive
            time.sleep(1.5)
            assert lock_holder.is_owned() is True
            rival = InterviewTurnLock(str(day4_interview.id), ttl_seconds=5)
            assert rival.acquire() is False
        finally:
            assert lock_holder.release() is True


@pytest.mark.django_db(transaction=True)
class TestDay4SyntheticEndToEndLifecycle:

    @pytest.mark.asyncio
    async def test_complete_synthetic_interview_lifecycle_greeting_q1_followup_q2_q3_closing_terminal(self, day4_interview):
        """
        Task E: End-to-end synthetic lifecycle with mocked Nemotron + Chatterbox:
        WS ready (Joining) -> InMeeting -> Greeting -> "Mhm." (no interrupt/advance) ->
        Q1 -> follow-up -> Q2 -> Q3 -> closing -> STATUS_COMPLETED -> bot.stopped cleanup.
        """
        ws_path = f"/meetstream/control/{day4_interview.id}/{day4_interview.meetstream_webhook_token}/"
        events_url = f"/api/v1/interviews/meetstream/events/{day4_interview.id}/{day4_interview.meetstream_webhook_token}/"
        transcript_url = f"/api/v1/interviews/meetstream/transcript/{day4_interview.id}/{day4_interview.meetstream_webhook_token}/"
        client = APIClient()

        q1, q2, q3 = await sync_to_async(lambda: list(day4_interview.questions.order_by("sequence_number")))()

        mock_tts = MagicMock()
        mock_tts.synthesize.return_value = MagicMock(audio_bytes=_wav_from_pcm16(_pcm16_ramp(4800)))

        comm = WebsocketCommunicator(application, ws_path)
        assert (await comm.connect())[0] is True

        # 1. WS ready while still Joining -> zero greeting triggered
        with patch("interviews.tasks.trigger_initial_ai_greeting.delay") as mock_ws_greet:
            await comm.send_json_to({"type": "ready", "bot_id": day4_interview.meetstream_bot_id})
            ack = await comm.receive_json_from()
            assert ack["type"] == "ready_ack"
            mock_ws_greet.assert_not_called()

        # 2. InMeeting arrives -> triggers greeting once and delivers audio over WS
        with patch("integrations.speech.factory.SpeechProviderFactory.get_tts_provider", return_value=mock_tts), \
             patch("interviews.webhook_views.trigger_initial_ai_greeting.delay") as mock_wh_greet:
            r_admit = await sync_to_async(client.post)(
                events_url,
                {"bot_id": day4_interview.meetstream_bot_id, "bot_status": "InMeeting", "event_id": "e2e_admit"},
                format="json",
            )
            assert r_admit.data["greeting_triggered"] is True
            mock_wh_greet.assert_called_once()

            greet_res = await sync_to_async(TranscriptProcessingService.deliver_initial_ai_greeting)(str(day4_interview.id))
            assert greet_res["audio_delivered"] is True
            greet_frame = await comm.receive_json_from()
            assert greet_frame["command"] == "sendaudio"

        # Wait briefly for greeting playback task to finalize speaking state
        await asyncio.sleep(0.05)

        # 3. Short acknowledgement during active AI speech does NOT interrupt or advance
        day4_interview.is_ai_speaking = True
        await sync_to_async(day4_interview.save)(update_fields=["is_ai_speaking"])
        with patch("interviews.webhook_views.process_live_transcript_turn.apply_async"):
            r_mhm = await sync_to_async(client.post)(
                transcript_url,
                {"bot_id": day4_interview.meetstream_bot_id, "speakerName": "Day Four Candidate", "transcript": "Mhm.", "end_of_turn": False},
                format="json",
            )
            assert r_mhm.status_code == 200
        await sync_to_async(day4_interview.refresh_from_db)()
        assert day4_interview.is_ai_speaking is True
        day4_interview.is_ai_speaking = False
        await sync_to_async(day4_interview.save)(update_fields=["is_ai_speaking"])

        # 4. Q1 -> follow-up -> Q2 -> Q3 -> Closing
        with patch("integrations.speech.factory.SpeechProviderFactory.get_tts_provider", return_value=mock_tts), \
             patch("interviews.services.dialogue_service.NemotronDialogueService.generate_dialogue_turn") as mock_llm:
            mock_llm.side_effect = [
                DialogueTurnResponse(message="Can you explain reference cycles in Python?", response_type="follow_up", next_action="follow_up", related_question_id=q1.id),
                DialogueTurnResponse(message="Great. Next, how do you persist Redis data?", response_type="question", next_action="continue", related_question_id=q1.id),
                DialogueTurnResponse(message="Good. Finally, how do you ensure webhook idempotency?", response_type="question", next_action="continue", related_question_id=q2.id),
                DialogueTurnResponse(message="Well explained. Let us wrap up.", response_type="question", next_action="continue", related_question_id=q3.id),
                DialogueTurnResponse(message="Thank you for your time today. That concludes our technical interview.", response_type="closing", next_action="complete"),
            ]
            for answer in (
                "Python uses reference counting for memory.",
                "The cyclic garbage collector handles cycles.",
                "Redis uses RDB snapshots and AOF logs.",
                "We store idempotency keys with unique constraints.",
                "Thank you, happy to finish up.",
            ):
                entry = await sync_to_async(TranscriptProcessingService.ingest_transcript_event)(
                    interview=day4_interview,
                    bot_id=day4_interview.meetstream_bot_id,
                    transcript_text=answer,
                    speaker_name="Day Four Candidate",
                )
                ai_entry = await sync_to_async(TranscriptProcessingService.process_candidate_turn)(
                    str(day4_interview.id), entry.id
                )
                assert ai_entry is not None
                frame = await comm.receive_json_from()
                assert frame["command"] == "sendaudio"
                await asyncio.sleep(0.05)

        assert [c.kwargs["current_question"] for c in mock_llm.call_args_list] == [q1, q1, q2, q3, None]
        assert [c.kwargs["is_closing"] for c in mock_llm.call_args_list] == [False, False, False, False, True]

        await sync_to_async(day4_interview.refresh_from_db)()
        assert day4_interview.status == Interview.STATUS_COMPLETED

        # 5. Terminal bot.stopped cleans up Redis presence and keeps is_ai_speaking=False
        with patch("evaluations.tasks.generate_evaluation_task.delay"):
            r_stop = await sync_to_async(client.post)(
                events_url,
                {"bot_id": day4_interview.meetstream_bot_id, "bot_status": "Stopped", "event_id": "e2e_stop"},
                format="json",
            )
            assert r_stop.status_code == 200

        await sync_to_async(day4_interview.refresh_from_db)()
        assert day4_interview.is_ai_speaking is False
        assert day4_interview.bot_status == "done"
        assert await sync_to_async(TranscriptProcessingService.has_active_websocket_bridge_in_redis)(str(day4_interview.id)) is False
        await comm.disconnect()
