import asyncio
import struct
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
from interviews.consumers import MeetStreamBridgeManager
from interviews.models import Interview, InterviewEvent, InterviewQuestion, TranscriptEntry
from interviews.services.dialogue_service import DialogueTurnResponse, NemotronDialogueService
from interviews.services.meetstream_service import TranscriptProcessingService
from interviews.services.ws_presence import clear_ws_presence_and_group
from jobs.models import Job


def _pcm16_silence(samples: int = 4800) -> bytes:
    return struct.pack(f"<{samples}h", *([0] * samples))


@pytest.fixture
def day2_interview(db):
    uid = uuid.uuid4().hex[:8]
    user = User.objects.create_user(
        email=f"day2_recruiter_{uid}@example.com",
        password="TestPassword123!",
        is_active=True,
    )
    candidate = Candidate.objects.create(
        created_by=user,
        full_name="Day Two Candidate",
        email=f"day2_cand_{uid}@example.com",
    )
    job = Job.objects.create(
        created_by=user,
        title="Python Backend Engineer",
        description="Build reliable distributed backends.",
    )
    interview = Interview.objects.create(
        created_by=user,
        candidate=candidate,
        job=job,
        status=Interview.STATUS_IN_PROGRESS,
        bot_status="in_call",
        started_at=timezone.now(),
        meeting_url=f"https://meet.google.com/day2-{uid[:4]}",
        meetstream_bot_id=f"bot_day2_{uid}",
        meetstream_webhook_token=f"tok_day2_{uid}_secret",
        plan_data={
            "bot_name": "AI Technical Interviewer",
            "introduction": "Welcome to your interview.",
            "closing_statement": "Thank you for your time today. That concludes our interview.",
        },
    )
    InterviewQuestion.objects.create(
        interview=interview,
        sequence_number=1,
        question_text="How does Python memory management work?",
        suggested_follow_up="How does cyclic garbage collection complement reference counting?",
    )
    InterviewQuestion.objects.create(
        interview=interview,
        sequence_number=2,
        question_text="How do you optimize slow PostgreSQL queries?",
        suggested_follow_up="How do you inspect an EXPLAIN ANALYZE plan?",
    )
    InterviewQuestion.objects.create(
        interview=interview,
        sequence_number=3,
        question_text="How do you design idempotent webhook handlers?",
        suggested_follow_up="How do you prevent race conditions under concurrent retries?",
    )
    yield interview
    clear_ws_presence_and_group(str(interview.id))
    MeetStreamBridgeManager.clear_all()


@pytest.mark.django_db(transaction=True)
class TestDay2InterruptionFilteringAndDebounce:

    def test_acknowledgements_and_fragments_do_not_interrupt_ai_playback(self, day2_interview):
        day2_interview.is_ai_speaking = True
        day2_interview.last_turn_processed = 1
        day2_interview.save(update_fields=["is_ai_speaking", "last_turn_processed"])
        pid = TranscriptProcessingService._create_playback_event(day2_interview, 1)

        client = APIClient()
        url = f"/api/v1/interviews/meetstream/transcript/{day2_interview.id}/{day2_interview.meetstream_webhook_token}/"

        mock_channel_layer = MagicMock()
        mock_channel_layer.group_send = AsyncMock()
        MeetStreamBridgeManager.clear_all()

        with patch("channels.layers.get_channel_layer", return_value=mock_channel_layer), \
             patch("interviews.webhook_views.process_live_transcript_turn.apply_async"):
            for phrase in ("Mhm.", "OK", "Got you.", "Hello.", "I", "Yeah", "Right."):
                resp = client.post(
                    url,
                    {
                        "bot_id": day2_interview.meetstream_bot_id,
                        "speakerName": "Day Two Candidate",
                        "speakerId": "cand_1",
                        "transcript": phrase,
                        "end_of_turn": False,
                    },
                    format="json",
                )
                assert resp.status_code == 200

        mock_channel_layer.group_send.assert_not_called()
        day2_interview.refresh_from_db()
        assert day2_interview.is_ai_speaking is True
        pb = InterviewEvent.objects.get(interview=day2_interview, idempotency_key=f"playback_{day2_interview.id}_{pid}")
        assert pb.processing_status == InterviewEvent.STATUS_PENDING

    def test_genuine_interruption_clears_playback_and_debounces_duplicate_fragments(self, day2_interview):
        day2_interview.is_ai_speaking = True
        day2_interview.last_turn_processed = 1
        day2_interview.save(update_fields=["is_ai_speaking", "last_turn_processed"])
        pid = TranscriptProcessingService._create_playback_event(day2_interview, 1)

        client = APIClient()
        url = f"/api/v1/interviews/meetstream/transcript/{day2_interview.id}/{day2_interview.meetstream_webhook_token}/"

        mock_channel_layer = MagicMock()
        mock_channel_layer.group_send = AsyncMock()
        MeetStreamBridgeManager.clear_all()

        with patch("channels.layers.get_channel_layer", return_value=mock_channel_layer), \
             patch("interviews.webhook_views.process_live_transcript_turn.apply_async"):
            # 1. Genuine interruption (partial)
            r1 = client.post(
                url,
                {
                    "bot_id": day2_interview.meetstream_bot_id,
                    "speakerName": "Day Two Candidate",
                    "speakerId": "cand_1",
                    "transcript": "Hold on, I want to clarify my previous point.",
                    "end_of_turn": False,
                },
                format="json",
            )
            assert r1.status_code == 200
            assert mock_channel_layer.group_send.call_count == 1

            # 2. Duplicate/repeated STT final fragment on same entry_id -> debounced, zero extra interrupts
            r2 = client.post(
                url,
                {
                    "bot_id": day2_interview.meetstream_bot_id,
                    "speakerName": "Day Two Candidate",
                    "speakerId": "cand_1",
                    "transcript": "Hold on, I want to clarify my previous point about Redis.",
                    "end_of_turn": True,
                },
                format="json",
            )
            assert r2.status_code == 200
            assert r2.data["entry_id"] == r1.data["entry_id"]
            assert mock_channel_layer.group_send.call_count == 1

        day2_interview.refresh_from_db()
        assert day2_interview.is_ai_speaking is False
        pb = InterviewEvent.objects.get(interview=day2_interview, idempotency_key=f"playback_{day2_interview.id}_{pid}")
        assert pb.processing_status == InterviewEvent.STATUS_IGNORED
        assert pb.payload["interrupted"] is True

        # Direct debounce check even if a new playback somehow became speaking within debounce window
        day2_interview.is_ai_speaking = True
        day2_interview.save(update_fields=["is_ai_speaking"])
        dup_res = TranscriptProcessingService.handle_candidate_interruption(
            str(day2_interview.id),
            utterance_text="Hold on, clarifying again.",
            transcript_entry_id=r1.data["entry_id"],
        )
        assert dup_res["status"] == "ignored"
        assert dup_res["reason"] == "debounced_duplicate_utterance"


@pytest.mark.django_db(transaction=True)
class TestDay2QuestionProgressionAndClosing:

    def test_short_acknowledgements_do_not_advance_questions_while_concise_technical_answers_do(self, day2_interview):
        q1, q2, q3 = list(day2_interview.questions.order_by("sequence_number"))

        mock_tts = MagicMock()
        mock_tts.synthesize.return_value = MagicMock(audio_bytes=_pcm16_silence(4800))

        with patch("integrations.speech.factory.SpeechProviderFactory.get_tts_provider", return_value=mock_tts), \
             patch("interviews.services.meetstream_service.TranscriptProcessingService.stream_tts_audio_to_meet", return_value=True), \
             patch("interviews.services.dialogue_service.NemotronDialogueService.generate_dialogue_turn") as mock_llm:
            mock_llm.return_value = DialogueTurnResponse(
                message="Take your time, how does Python manage memory?",
                response_type="question",
                next_action="continue",  # Even if LLM says continue, acknowledgement must NOT retire Q1
                related_question_id=q1.id,
            )
            for ack_text in ("Mhm.", "OK.", "Got you."):
                cand_ack = TranscriptProcessingService.ingest_transcript_event(
                    interview=day2_interview,
                    bot_id=day2_interview.meetstream_bot_id,
                    transcript_text=ack_text,
                    speaker_name="Day Two Candidate",
                )
                TranscriptProcessingService.process_candidate_turn(str(day2_interview.id), cand_ack.id)
                assert mock_llm.call_args.kwargs["current_question"] == q1

            # Concise meaningful technical answer ("Reference counting") IS substantive and advances Q1 -> Q2
            mock_llm.return_value = DialogueTurnResponse(
                message="Good, moving to PostgreSQL.",
                response_type="question",
                next_action="continue",
                related_question_id=q1.id,
            )
            cand_short_tech = TranscriptProcessingService.ingest_transcript_event(
                interview=day2_interview,
                bot_id=day2_interview.meetstream_bot_id,
                transcript_text="Reference counting.",
                speaker_name="Day Two Candidate",
            )
            TranscriptProcessingService.process_candidate_turn(str(day2_interview.id), cand_short_tech.id)
            assert mock_llm.call_args.kwargs["current_question"] == q1

            cand_q2 = TranscriptProcessingService.ingest_transcript_event(
                interview=day2_interview,
                bot_id=day2_interview.meetstream_bot_id,
                transcript_text="I inspect indexes and EXPLAIN ANALYZE.",
                speaker_name="Day Two Candidate",
            )
            TranscriptProcessingService.process_candidate_turn(str(day2_interview.id), cand_q2.id)
            assert mock_llm.call_args.kwargs["current_question"] == q2

    def test_q1_q2_q3_followup_progression_and_closing_without_q3_loop(self, day2_interview):
        q1, q2, q3 = list(day2_interview.questions.order_by("sequence_number"))
        mock_tts = MagicMock()
        mock_tts.synthesize.return_value = MagicMock(audio_bytes=_pcm16_silence(4800))

        with patch("integrations.speech.factory.SpeechProviderFactory.get_tts_provider", return_value=mock_tts), \
             patch("interviews.services.meetstream_service.TranscriptProcessingService.stream_tts_audio_to_meet", return_value=True), \
             patch("interviews.services.dialogue_service.NemotronDialogueService.generate_dialogue_turn") as mock_llm:
            mock_llm.side_effect = [
                DialogueTurnResponse(message="Can you explain cyclic GC?", response_type="follow_up", next_action="follow_up", related_question_id=q1.id),
                DialogueTurnResponse(message="Great, let us talk about PostgreSQL queries.", response_type="question", next_action="continue", related_question_id=q1.id),
                DialogueTurnResponse(message="Nice, now how do you design idempotent webhooks?", response_type="question", next_action="continue", related_question_id=q2.id),
                DialogueTurnResponse(message="Solid webhook design.", response_type="question", next_action="continue", related_question_id=q3.id),
                DialogueTurnResponse(message="Thank you for joining today. That concludes our interview.", response_type="closing", next_action="complete"),
            ]

            for text in (
                "Python uses reference counting for objects.",
                "Cyclic GC cleans reference cycles periodically.",
                "We check EXPLAIN ANALYZE and add composite indexes.",
                "We store idempotency keys in a unique Postgres constraint.",
                "Thank you, happy to wrap up.",
            ):
                entry = TranscriptProcessingService.ingest_transcript_event(
                    interview=day2_interview,
                    bot_id=day2_interview.meetstream_bot_id,
                    transcript_text=text,
                    speaker_name="Day Two Candidate",
                )
                TranscriptProcessingService.process_candidate_turn(str(day2_interview.id), entry.id)

        asked_targets = [c.kwargs["current_question"] for c in mock_llm.call_args_list]
        closing_flags = [c.kwargs["is_closing"] for c in mock_llm.call_args_list]
        assert asked_targets == [q1, q1, q2, q3, None]
        assert closing_flags == [False, False, False, False, True]
        day2_interview.refresh_from_db()
        assert day2_interview.status == Interview.STATUS_COMPLETED

    def test_fallback_closing_and_no_q3_loop_when_nemotron_unavailable(self, day2_interview):
        q1, q2, q3 = list(day2_interview.questions.order_by("sequence_number"))
        mock_tts = MagicMock()
        mock_tts.synthesize.return_value = MagicMock(audio_bytes=_pcm16_silence(4800))

        # Force deterministic fallback path (empty API key)
        with patch("integrations.speech.factory.SpeechProviderFactory.get_tts_provider", return_value=mock_tts), \
             patch("interviews.services.meetstream_service.TranscriptProcessingService.stream_tts_audio_to_meet", return_value=True), \
             patch.dict("os.environ", {"NVIDIA_API_KEY": ""}, clear=False):
            for text in (
                "Reference counting and generational GC.",
                "Use partial indexes and vacuum tuning.",
                "Use unique idempotency keys inside atomic transactions.",
                "Everything looks clear to me.",
            ):
                entry = TranscriptProcessingService.ingest_transcript_event(
                    interview=day2_interview,
                    bot_id=day2_interview.meetstream_bot_id,
                    transcript_text=text,
                    speaker_name="Day Two Candidate",
                )
                TranscriptProcessingService.process_candidate_turn(str(day2_interview.id), entry.id)

        day2_interview.refresh_from_db()
        assert day2_interview.status == Interview.STATUS_COMPLETED
        last_ai = TranscriptEntry.objects.filter(interview=day2_interview, speaker=TranscriptEntry.SPEAKER_AI).order_by("-sequence_number").first()
        assert "concludes our interview" in last_ai.text.lower()

    def test_candidate_request_to_move_forward_advances_question(self, day2_interview):
        q1, q2, q3 = list(day2_interview.questions.order_by("sequence_number"))
        mock_tts = MagicMock()
        mock_tts.synthesize.return_value = MagicMock(audio_bytes=_pcm16_silence(4800))

        with patch("integrations.speech.factory.SpeechProviderFactory.get_tts_provider", return_value=mock_tts), \
             patch("interviews.services.meetstream_service.TranscriptProcessingService.stream_tts_audio_to_meet", return_value=True), \
             patch("interviews.services.dialogue_service.NemotronDialogueService.generate_dialogue_turn") as mock_llm:
            mock_llm.return_value = DialogueTurnResponse(
                message="Sure, let us move to PostgreSQL optimization.",
                response_type="question",
                next_action="continue",
                related_question_id=q2.id,
            )
            entry = TranscriptProcessingService.ingest_transcript_event(
                interview=day2_interview,
                bot_id=day2_interview.meetstream_bot_id,
                transcript_text="Can we move to the next question?",
                speaker_name="Day Two Candidate",
            )
            TranscriptProcessingService.process_candidate_turn(str(day2_interview.id), entry.id)

            assert mock_llm.call_args.kwargs["current_question"] == q2
            assert mock_llm.call_args.kwargs["candidate_intent"] == "skip_or_advance"

            # Next candidate answer must still be evaluated against Q2 (not skipped past Q2)
            ans_q2 = TranscriptProcessingService.ingest_transcript_event(
                interview=day2_interview,
                bot_id=day2_interview.meetstream_bot_id,
                transcript_text="We analyze query plans with EXPLAIN ANALYZE.",
                speaker_name="Day Two Candidate",
            )
            TranscriptProcessingService.process_candidate_turn(str(day2_interview.id), ans_q2.id)
            assert mock_llm.call_args.kwargs["current_question"] == q2

    def test_candidate_exit_request_triggers_closing_and_completes(self, day2_interview):
        mock_tts = MagicMock()
        mock_tts.synthesize.return_value = MagicMock(audio_bytes=_pcm16_silence(4800))

        with patch("integrations.speech.factory.SpeechProviderFactory.get_tts_provider", return_value=mock_tts), \
             patch("interviews.services.meetstream_service.TranscriptProcessingService.stream_tts_audio_to_meet", return_value=True), \
             patch("interviews.services.dialogue_service.NemotronDialogueService.generate_dialogue_turn") as mock_llm:
            mock_llm.return_value = DialogueTurnResponse(
                message="Understood, thank you for your time. Have a great day!",
                response_type="closing",
                next_action="complete",
            )
            entry = TranscriptProcessingService.ingest_transcript_event(
                interview=day2_interview,
                bot_id=day2_interview.meetstream_bot_id,
                transcript_text="I need to leave, can I end the interview?",
                speaker_name="Day Two Candidate",
            )
            ai_entry = TranscriptProcessingService.process_candidate_turn(str(day2_interview.id), entry.id)

        assert ai_entry is not None
        assert mock_llm.call_args.kwargs["is_closing"] is True
        assert mock_llm.call_args.kwargs["current_question"] is None
        day2_interview.refresh_from_db()
        assert day2_interview.status == Interview.STATUS_COMPLETED


@pytest.mark.django_db(transaction=True)
class TestDay2TranscriptPersistenceAndHeartbeatCompatibility:

    def test_interrupted_generation_does_not_create_spoken_ai_transcript(self, day2_interview):
        cand_entry = TranscriptProcessingService.ingest_transcript_event(
            interview=day2_interview,
            bot_id=day2_interview.meetstream_bot_id,
            transcript_text="Reference counting tracks object references.",
            speaker_name="Day Two Candidate",
        )
        mock_tts = MagicMock()
        mock_tts.synthesize.return_value = MagicMock(audio_bytes=_pcm16_silence(4800))

        def interrupt_during_dialogue(*args, **kwargs):
            TranscriptProcessingService.handle_candidate_interruption(str(day2_interview.id), force=True)
            return DialogueTurnResponse(
                message="This response should never be saved as spoken.",
                response_type="question",
                next_action="continue",
            )

        with patch("integrations.speech.factory.SpeechProviderFactory.get_tts_provider", return_value=mock_tts), \
             patch("interviews.services.dialogue_service.NemotronDialogueService.generate_dialogue_turn", side_effect=interrupt_during_dialogue), \
             patch("interviews.services.meetstream_service.TranscriptProcessingService.stream_tts_audio_to_meet") as mock_stream:
            res = TranscriptProcessingService.process_candidate_turn(str(day2_interview.id), cand_entry.id)

        assert res is None
        mock_stream.assert_not_called()
        assert TranscriptEntry.objects.filter(interview=day2_interview, speaker=TranscriptEntry.SPEAKER_AI).count() == 0
        audit_evt = InterviewEvent.objects.get(
            interview=day2_interview,
            idempotency_key=f"live_ai_turn_{day2_interview.id}_{cand_entry.id}",
        )
        assert audit_evt.processing_status == InterviewEvent.STATUS_IGNORED
        assert audit_evt.payload["interrupted"] is True
        assert audit_evt.payload["audio_delivered"] is False

    def test_failed_tts_does_not_create_spoken_ai_transcript_and_preserves_candidate_entry(self, day2_interview):
        cand_entry = TranscriptProcessingService.ingest_transcript_event(
            interview=day2_interview,
            bot_id=day2_interview.meetstream_bot_id,
            transcript_text="We use connection pooling with pgBouncer.",
            speaker_name="Day Two Candidate",
        )
        mock_tts = MagicMock()
        mock_tts.synthesize.side_effect = RuntimeError("Chatterbox gRPC error")

        with patch("integrations.speech.factory.SpeechProviderFactory.get_tts_provider", return_value=mock_tts), \
             patch("interviews.services.dialogue_service.NemotronDialogueService.generate_dialogue_turn", return_value=DialogueTurnResponse(
                 message="How do you tune pool size?", response_type="follow_up", next_action="follow_up"
             )):
            res = TranscriptProcessingService.process_candidate_turn(str(day2_interview.id), cand_entry.id)

        assert res is None
        assert TranscriptEntry.objects.filter(interview=day2_interview, speaker=TranscriptEntry.SPEAKER_AI).count() == 0
        cand_entry.refresh_from_db()
        assert cand_entry.is_processed is False
        day2_interview.refresh_from_db()
        assert day2_interview.is_ai_speaking is False
        audit_evt = InterviewEvent.objects.get(
            interview=day2_interview,
            idempotency_key=f"live_ai_turn_{day2_interview.id}_{cand_entry.id}",
        )
        assert audit_evt.processing_status == InterviewEvent.STATUS_FAILED
        assert audit_evt.payload["audio_generated"] is False
        assert audit_evt.payload["audio_delivered"] is False

    def test_failed_ws_delivery_does_not_create_spoken_ai_transcript_and_safe_retry_avoids_duplicates(self, day2_interview):
        cand_entry = TranscriptProcessingService.ingest_transcript_event(
            interview=day2_interview,
            bot_id=day2_interview.meetstream_bot_id,
            transcript_text="We store webhook event IDs with unique indexes.",
            speaker_name="Day Two Candidate",
        )
        mock_tts = MagicMock()
        mock_tts.synthesize.return_value = MagicMock(audio_bytes=_pcm16_silence(4800))

        with patch("integrations.speech.factory.SpeechProviderFactory.get_tts_provider", return_value=mock_tts), \
             patch("interviews.services.dialogue_service.NemotronDialogueService.generate_dialogue_turn", return_value=DialogueTurnResponse(
                 message="How do you handle duplicate payloads?", response_type="follow_up", next_action="follow_up"
             )):
            # 1. No active WebSocket -> stream_tts_audio_to_meet returns False -> no AI transcript saved
            res_fail = TranscriptProcessingService.process_candidate_turn(str(day2_interview.id), cand_entry.id)
            assert res_fail is None
            assert TranscriptEntry.objects.filter(interview=day2_interview, speaker=TranscriptEntry.SPEAKER_AI).count() == 0
            cand_entry.refresh_from_db()
            assert cand_entry.is_processed is False

            # 2. Retry succeeds when WebSocket delivery succeeds -> exactly 1 AI transcript, playback_confirmed=False
            with patch("interviews.services.meetstream_service.TranscriptProcessingService.stream_tts_audio_to_meet", return_value=True):
                res_ok = TranscriptProcessingService.process_candidate_turn(str(day2_interview.id), cand_entry.id)
                assert res_ok is not None
                assert TranscriptEntry.objects.filter(interview=day2_interview, speaker=TranscriptEntry.SPEAKER_AI).count() == 1

                # 3. Duplicate execution skips without duplicate AI transcript
                res_dup = TranscriptProcessingService.process_candidate_turn(str(day2_interview.id), cand_entry.id)
                assert res_dup is None
                assert TranscriptEntry.objects.filter(interview=day2_interview, speaker=TranscriptEntry.SPEAKER_AI).count() == 1

        turn_evt = InterviewEvent.objects.get(
            interview=day2_interview,
            idempotency_key=f"live_ai_turn_{day2_interview.id}_{cand_entry.id}",
        )
        assert turn_evt.processing_status == InterviewEvent.STATUS_PROCESSED
        assert turn_evt.payload["audio_delivered"] is True
        assert turn_evt.payload["playback_confirmed"] is False

    @pytest.mark.asyncio
    async def test_healthy_websocket_stays_alive_during_extended_candidate_inactivity(self, day2_interview):
        """
        Task D compatibility: With default MEETSTREAM_WS_MAX_IDLE_REFRESH_SECONDS=0,
        a healthy connection during an extended silent thinking pause (>180s) continues
        refreshing Redis presence and is NOT closed prematurely.
        """
        path = f"/meetstream/control/{day2_interview.id}/{day2_interview.meetstream_webhook_token}/"
        with override_settings(
            MEETSTREAM_WS_PRESENCE_TTL_SECONDS=2,
            MEETSTREAM_WS_HEARTBEAT_INTERVAL_SECONDS=0.2,
            MEETSTREAM_WS_MAX_IDLE_REFRESH_SECONDS=0,
        ):
            comm = WebsocketCommunicator(application, path)
            connected, _ = await comm.connect()
            assert connected is True

            consumer = MeetStreamBridgeManager.get_bridge(str(day2_interview.id))
            assert consumer is not None
            # Simulate 600s elapsed since last JSON frame (candidate thinking silently)
            consumer._last_activity_monotonic = consumer._monotonic_time() - 600.0
            await asyncio.sleep(0.55)

            assert consumer.is_connection_dead() is False
            assert await sync_to_async(TranscriptProcessingService.has_active_websocket_bridge_in_redis)(str(day2_interview.id)) is True
            await comm.disconnect()
