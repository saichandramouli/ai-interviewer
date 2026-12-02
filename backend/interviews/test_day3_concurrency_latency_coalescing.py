import struct
import threading
import time
import uuid
from unittest.mock import MagicMock, patch

import pytest
from django.conf import settings
from django.db import connections
from django.test import override_settings
from django.utils import timezone

from accounts.models import User
from candidates.models import Candidate
from integrations.speech.tts.chatterbox import NVIDIAChatterboxTTSProvider
from interviews.models import Interview, InterviewEvent, InterviewQuestion, TranscriptEntry
from interviews.services.dialogue_service import DialogueTurnResponse, NemotronDialogueService
from interviews.services.meetstream_service import TranscriptProcessingService, TurnDeferredError
from interviews.services.turn_lock import InterviewTurnLock
from interviews.tasks import process_live_transcript_turn
from jobs.models import Job


def _pcm16_silence(samples: int = 4800) -> bytes:
    return struct.pack(f"<{samples}h", *([0] * samples))


def _make_interview(user, candidate, job, suffix: str) -> Interview:
    interview = Interview.objects.create(
        created_by=user,
        candidate=candidate,
        job=job,
        status=Interview.STATUS_IN_PROGRESS,
        bot_status="in_call",
        started_at=timezone.now(),
        meeting_url=f"https://meet.google.com/day3-{suffix[:4]}",
        meetstream_bot_id=f"bot_day3_{suffix}",
        meetstream_webhook_token=f"tok_day3_{suffix}_secret",
        plan_data={"bot_name": "AI Technical Interviewer"},
    )
    InterviewQuestion.objects.create(
        interview=interview,
        sequence_number=1,
        question_text="Explain how you design fault-tolerant distributed queues.",
    )
    return interview


@pytest.fixture
def two_interviews(db):
    uid = uuid.uuid4().hex[:8]
    user = User.objects.create_user(
        email=f"day3_recruiter_{uid}@example.com",
        password="TestPassword123!",
        is_active=True,
    )
    cand_a = Candidate.objects.create(
        created_by=user,
        full_name="Candidate A",
        email=f"day3_a_{uid}@example.com",
    )
    cand_b = Candidate.objects.create(
        created_by=user,
        full_name="Candidate B",
        email=f"day3_b_{uid}@example.com",
    )
    job = Job.objects.create(
        created_by=user,
        title="Backend Systems Engineer",
        description="Distributed systems & Celery optimization.",
    )
    int_a = _make_interview(user, cand_a, job, f"a_{uid}")
    int_b = _make_interview(user, cand_b, job, f"b_{uid}")
    return int_a, int_b


@pytest.mark.django_db(transaction=True)
class TestDay3ConcurrencyAndTurnLocks:

    def test_celery_queue_routing_separates_live_turns_from_planning(self):
        routes = getattr(settings, "CELERY_TASK_ROUTES", {})
        assert routes["interviews.tasks.process_live_transcript_turn"]["queue"] == "live_turns"
        assert routes["interviews.tasks.trigger_initial_ai_greeting"]["queue"] == "live_turns"
        assert routes["interviews.generate_plan_task"]["queue"] == "ai_planning"
        assert routes["interviews.send_candidate_invitation_email_task"]["queue"] == "default"
        assert getattr(settings, "CELERY_WORKER_CONCURRENCY", 1) >= 2

    def test_lock_ownership_prevents_stale_worker_from_releasing_newer_lock(self, two_interviews):
        int_a, _ = two_interviews
        lock_1 = InterviewTurnLock(str(int_a.id), ttl_seconds=1)
        assert lock_1.acquire() is True

        # Simulate worker 1 stall/crash past TTL; worker 2 acquires new lock
        time.sleep(1.2)
        lock_2 = InterviewTurnLock(str(int_a.id), ttl_seconds=15)
        assert lock_2.acquire() is True

        # Stale worker 1 tries to release -> MUST NOT delete lock_2
        assert lock_1.release() is False
        lock_3 = InterviewTurnLock(str(int_a.id), ttl_seconds=15)
        assert lock_3.acquire() is False

        assert lock_2.release() is True

    def test_worker_crash_recovery_releases_lock_after_ttl(self, two_interviews):
        int_a, _ = two_interviews
        crashed_lock = InterviewTurnLock(str(int_a.id), ttl_seconds=1)
        assert crashed_lock.acquire() is True
        # Crashed worker never calls release(); after TTL, recovery worker acquires cleanly
        time.sleep(1.2)
        recovery_lock = InterviewTurnLock(str(int_a.id), ttl_seconds=10)
        assert recovery_lock.acquire() is True
        assert recovery_lock.release() is True

    def test_two_interviews_process_concurrently_without_slow_nemotron_blocking_other(self, two_interviews):
        int_a, int_b = two_interviews
        cand_a = TranscriptProcessingService.ingest_transcript_event(
            interview=int_a,
            bot_id=int_a.meetstream_bot_id,
            transcript_text="In interview A we use Kafka partitions.",
            speaker_name="Candidate A",
        )
        cand_b = TranscriptProcessingService.ingest_transcript_event(
            interview=int_b,
            bot_id=int_b.meetstream_bot_id,
            transcript_text="In interview B we use Redis Streams.",
            speaker_name="Candidate B",
        )

        a_entered_llm = threading.Event()
        release_a_llm = threading.Event()
        b_finished_before_a = []
        errors = []

        def fake_dialogue(interview, **kwargs):
            if str(interview.id) == str(int_a.id):
                a_entered_llm.set()
                release_a_llm.wait(timeout=5.0)
                return DialogueTurnResponse(
                    message="Slow turn A completed.",
                    response_type="question",
                    next_action="continue",
                )
            return DialogueTurnResponse(
                message="Fast turn B completed.",
                response_type="question",
                next_action="continue",
            )

        mock_tts = MagicMock()
        mock_tts.synthesize.return_value = MagicMock(audio_bytes=_pcm16_silence(4800))

        with patch("integrations.speech.factory.SpeechProviderFactory.get_tts_provider", return_value=mock_tts), \
             patch("interviews.services.meetstream_service.TranscriptProcessingService.stream_tts_audio_to_meet", return_value=True), \
             patch("interviews.services.dialogue_service.NemotronDialogueService.generate_dialogue_turn", side_effect=fake_dialogue):

            def run_a():
                try:
                    TranscriptProcessingService.process_candidate_turn(str(int_a.id), cand_a.id)
                except Exception as exc:
                    errors.append(exc)
                finally:
                    connections.close_all()

            def run_b():
                try:
                    TranscriptProcessingService.process_candidate_turn(str(int_b.id), cand_b.id)
                    b_finished_before_a.append(not release_a_llm.is_set())
                except Exception as exc:
                    errors.append(exc)
                finally:
                    connections.close_all()

            ta = threading.Thread(target=run_a)
            ta.start()
            assert a_entered_llm.wait(timeout=5.0) is True

            # Interview B finishes completely while Interview A is still blocked in Nemotron
            tb = threading.Thread(target=run_b)
            tb.start()
            tb.join(timeout=5.0)

            release_a_llm.set()
            ta.join(timeout=5.0)

        assert errors == []
        assert b_finished_before_a == [True]
        assert TranscriptEntry.objects.filter(interview=int_a, speaker=TranscriptEntry.SPEAKER_AI).count() == 1
        assert TranscriptEntry.objects.filter(interview=int_b, speaker=TranscriptEntry.SPEAKER_AI).count() == 1

    def test_same_interview_turns_serialize_and_defer_without_dropping(self, two_interviews):
        int_a, _ = two_interviews
        cand_1 = TranscriptProcessingService.ingest_transcript_event(
            interview=int_a,
            bot_id=int_a.meetstream_bot_id,
            transcript_text="First substantive answer on queues.",
            speaker_name="Candidate A",
        )
        cand_2 = TranscriptProcessingService.ingest_transcript_event(
            interview=int_a,
            bot_id=int_a.meetstream_bot_id,
            transcript_text="Second concurrent fragment.",
            speaker_name="Candidate A",
        )

        # Simulate active lock held by worker 1 -> worker 2 defers cleanly for Celery retry
        active_lock = InterviewTurnLock(str(int_a.id), ttl_seconds=15)
        assert active_lock.acquire() is True
        try:
            with pytest.raises(TurnDeferredError):
                TranscriptProcessingService.process_candidate_turn(
                    str(int_a.id),
                    cand_2.id,
                    defer_if_busy=True,
                )
        finally:
            active_lock.release()

        # Simulate Celery task retry when is_ai_speaking=True (never silently drops cand_2!)
        int_a.is_ai_speaking = True
        int_a.save(update_fields=["is_ai_speaking"])
        with patch.object(process_live_transcript_turn, "retry", side_effect=RuntimeError("RETRY_TRIGGERED")) as mock_retry:
            with pytest.raises(RuntimeError, match="RETRY_TRIGGERED"):
                process_live_transcript_turn(str(int_a.id), cand_2.id)
            mock_retry.assert_called_once()
        cand_2.refresh_from_db()
        assert cand_2.is_processed is False


@pytest.mark.django_db(transaction=True)
class TestDay3CoalescingInstrumentationAndTTS:

    def test_candidate_fragments_coalesce_into_single_turn_preserving_original_entries(self, two_interviews):
        int_a, _ = two_interviews
        f1 = TranscriptProcessingService.ingest_transcript_event(
            interview=int_a,
            bot_id=int_a.meetstream_bot_id,
            transcript_text="I",
            speaker_name="Candidate A",
        )
        f2 = TranscriptProcessingService.ingest_transcript_event(
            interview=int_a,
            bot_id=int_a.meetstream_bot_id,
            transcript_text="used Redis Streams",
            speaker_name="Candidate A",
        )
        f3 = TranscriptProcessingService.ingest_transcript_event(
            interview=int_a,
            bot_id=int_a.meetstream_bot_id,
            transcript_text="with consumer groups.",
            speaker_name="Candidate A",
        )

        mock_tts = MagicMock()
        mock_tts.synthesize.return_value = MagicMock(audio_bytes=_pcm16_silence(4800))

        with patch("integrations.speech.factory.SpeechProviderFactory.get_tts_provider", return_value=mock_tts), \
             patch("interviews.services.meetstream_service.TranscriptProcessingService.stream_tts_audio_to_meet", return_value=True), \
             patch("interviews.services.dialogue_service.NemotronDialogueService.generate_dialogue_turn", return_value=DialogueTurnResponse(
                 message="Nice, how did you handle pending entries?",
                 response_type="follow_up",
                 next_action="follow_up",
             )) as mock_llm:
            ai_entry = TranscriptProcessingService.process_candidate_turn(str(int_a.id), f1.id)
            # Subsequent queued tasks for f2 & f3 see is_processed=True and skip cleanly
            assert TranscriptProcessingService.process_candidate_turn(str(int_a.id), f2.id) is None
            assert TranscriptProcessingService.process_candidate_turn(str(int_a.id), f3.id) is None

        assert ai_entry is not None
        assert mock_llm.call_count == 1
        assert mock_llm.call_args.kwargs["candidate_response_text"] == "I used Redis Streams with consumer groups."

        # All 3 original candidate rows are preserved AND explicitly marked processed
        for frag in (f1, f2, f3):
            frag.refresh_from_db()
            assert frag.is_processed is True
        assert TranscriptEntry.objects.filter(interview=int_a, speaker=TranscriptEntry.SPEAKER_CANDIDATE).count() == 3

        # Latency instrumentation recorded all stages without secrets
        evt = InterviewEvent.objects.get(interview=int_a, idempotency_key=f"live_ai_turn_{int_a.id}_{f1.id}")
        metrics = evt.payload["latency_metrics"]
        for field in (
            "candidate_received_at",
            "turn_started_at",
            "turn_completed_at",
            "queue_wait_ms",
            "lock_acquired_ms",
            "nemotron_ms",
            "tts_ms",
            "delivery_ms",
            "total_turn_ms",
            "coalesced_count",
            "coalesced_entry_ids",
        ):
            assert field in metrics
        assert metrics["coalesced_count"] == 3
        assert metrics["coalesced_entry_ids"] == [f1.id, f2.id, f3.id]

    def test_terminal_interview_rejects_new_work_and_clears_pending_candidate_entries(self, two_interviews):
        int_a, _ = two_interviews
        c1 = TranscriptProcessingService.ingest_transcript_event(
            interview=int_a,
            bot_id=int_a.meetstream_bot_id,
            transcript_text="Pending turn before termination.",
            speaker_name="Candidate A",
        )
        int_a.status = Interview.STATUS_FAILED
        int_a.bot_status = "done"
        int_a.save(update_fields=["status", "bot_status"])

        with patch("interviews.services.dialogue_service.NemotronDialogueService.generate_dialogue_turn") as mock_llm:
            assert TranscriptProcessingService.process_candidate_turn(str(int_a.id), c1.id) is None
            mock_llm.assert_not_called()

        c1.refresh_from_db()
        assert c1.is_processed is True

    def test_tts_failure_releases_lock_and_records_latency_audit(self, two_interviews):
        int_a, _ = two_interviews
        cand = TranscriptProcessingService.ingest_transcript_event(
            interview=int_a,
            bot_id=int_a.meetstream_bot_id,
            transcript_text="We use dead-letter queues.",
            speaker_name="Candidate A",
        )
        mock_tts = MagicMock()
        mock_tts.synthesize.side_effect = RuntimeError("Chatterbox timeout")

        with patch("integrations.speech.factory.SpeechProviderFactory.get_tts_provider", return_value=mock_tts), \
             patch("interviews.services.dialogue_service.NemotronDialogueService.generate_dialogue_turn", return_value=DialogueTurnResponse(
                 message="How do you replay DLQ messages?", response_type="follow_up", next_action="follow_up"
             )):
            res = TranscriptProcessingService.process_candidate_turn(str(int_a.id), cand.id)

        assert res is None
        int_a.refresh_from_db()
        assert int_a.is_ai_speaking is False
        # Turn lock was cleanly released
        check_lock = InterviewTurnLock(str(int_a.id), ttl_seconds=5)
        assert check_lock.acquire() is True
        check_lock.release()

        evt = InterviewEvent.objects.get(interview=int_a, idempotency_key=f"live_ai_turn_{int_a.id}_{cand.id}")
        assert evt.processing_status == InterviewEvent.STATUS_FAILED
        assert "latency_metrics" in evt.payload

    def test_nemotron_compact_prompt_and_timeout_config_and_chatterbox_client_reuse(self, two_interviews):
        int_a, _ = two_interviews
        with override_settings(NEMOTRON_TIMEOUT_SECONDS=18.5, NEMOTRON_MAX_TOKENS=400, NEMOTRON_HISTORY_TURNS=3):
            svc = NemotronDialogueService(api_key="dummy-key-never-called")
            assert svc.timeout == 18.5
            assert svc.max_tokens == 400
            assert svc.history_turns == 3

            mock_resp = MagicMock()
            mock_resp.status_code = 200
            mock_resp.json.return_value = {
                "choices": [{"message": {"content": '{"message": "Great.", "response_type": "question", "next_action": "continue"}'}}]
            }
            with patch.object(svc.session, "post", return_value=mock_resp) as mock_post:
                turn = svc.generate_dialogue_turn(
                    interview=int_a,
                    candidate_response_text="We use Redis locks.",
                    current_question=int_a.questions.first(),
                )
            assert turn.message == "Great."
            assert mock_post.call_args.kwargs["timeout"] == 18.5
            assert mock_post.call_args.kwargs["json"]["max_tokens"] == 400
            assert svc.last_call_metrics["fallback_used"] is False

        # Chatterbox provider caches gRPC client across segments (single TLS/channel init)
        provider = NVIDIAChatterboxTTSProvider(api_key="dummy-key")
        with patch("riva.client.Auth") as mock_auth, patch("riva.client.SpeechSynthesisService") as mock_svc_cls:
            mock_client = MagicMock()
            mock_client.synthesize.return_value = MagicMock(audio=_pcm16_silence(4800))
            mock_svc_cls.return_value = mock_client
            long_text = ("Sentence one explains distributed queues. " * 12) + ("Sentence two covers retries. " * 10)
            result = provider.synthesize(long_text)
            assert result.metadata["segments_count"] >= 2
            assert mock_auth.call_count == 1
            assert mock_svc_cls.call_count == 1
