import json
import os
from datetime import timedelta
from unittest.mock import MagicMock, patch

import pytest
import requests
from celery.exceptions import SoftTimeLimitExceeded
from django.contrib.auth import get_user_model
from django.utils import timezone

from candidates.models import Candidate
from evaluations.models import EvaluationResult
from evaluations.tasks import generate_evaluation_task
from interviews.models import Interview, InterviewEvent, InterviewQuestion, TranscriptEntry
from interviews.services.dialogue_service import DialogueTurnResponse
from interviews.services.lifecycle_service import detect_interrupted_dispatches
from interviews.services.meetstream_service import TranscriptProcessingService
from interviews.tasks import reconcile_active_meetstream_bots
from jobs.models import Job
from scripts.meetstream_test_dispatch import run_dispatch, validate_interview_for_dispatch

User = get_user_model()

pytestmark = pytest.mark.django_db


def _create_day11_interview(suffix="1", status=Interview.STATUS_IN_PROGRESS, bot_status="in_call", bot_id="bot_d11_1"):
    recruiter = User.objects.create_user(
        email=f"recruiter_d11_{suffix}@example.com",
        password="TestPassword123!",
    )
    candidate = Candidate.objects.create(
        full_name=f"Day11 Candidate {suffix}",
        email=f"cand_d11_{suffix}@example.com",
        consent_status=Candidate.CONSENT_GRANTED,
        consent_recorded_at=timezone.now(),
        consent_method="Candidate Web Portal Consent Form (MeetStream)",
        created_by=recruiter,
    )
    job = Job.objects.create(
        title="Senior Backend Engineer",
        description="Python, Django, distributed systems.",
        required_skills=["Python", "Django"],
        experience_requirements="5+ years",
        created_by=recruiter,
    )
    interview = Interview.objects.create(
        candidate=candidate,
        job=job,
        created_by=recruiter,
        initiation_type=Interview.INITIATION_MANUAL,
        status=status,
        bot_status=bot_status,
        meetstream_bot_id=bot_id,
        duration_limit_seconds=1800,
        plan_data={
            "introduction": "Welcome to your backend engineering interview.",
            "closing_statement": "Thank you for your time. Goodbye!",
            "max_follow_ups_per_question": 2,
        },
    )
    InterviewQuestion.objects.create(
        interview=interview,
        sequence_number=1,
        category="Python fundamentals",
        question_text="Explain Python's GIL.",
    )
    InterviewQuestion.objects.create(
        interview=interview,
        sequence_number=2,
        category="Django and REST APIs",
        question_text="How do you optimize N+1 queries in Django?",
    )
    InterviewQuestion.objects.create(
        interview=interview,
        sequence_number=3,
        category="Backend problem-solving and performance",
        question_text="How would you design API rate limiting?",
    )
    return recruiter, candidate, job, interview


# =============================================================================
# PART 1: Follow-Up Budget Accounting Tests
# =============================================================================


def test_short_acks_and_empty_fragments_do_not_consume_followup_budget():
    _, candidate, _, interview = _create_day11_interview("fu_ack")
    TranscriptEntry.objects.create(
        interview=interview,
        sequence_number=1,
        speaker=TranscriptEntry.SPEAKER_AI,
        text="Question 1: Explain Python's GIL.",
        timestamp=timezone.now(),
    )

    mock_tts = MagicMock()
    mock_tts.synthesize.return_value = MagicMock(audio_bytes=b"\x00\x01" * 800)

    recorded_calls = []

    def fake_dialogue(**kwargs):
        recorded_calls.append({
            "q_seq": kwargs["current_question"].sequence_number if kwargs.get("current_question") else None,
            "intent": kwargs.get("candidate_intent"),
            "follow_up_count": kwargs.get("follow_up_count"),
            "allow_follow_up": kwargs.get("allow_follow_up"),
        })
        intent = kwargs.get("candidate_intent")
        if intent == "acknowledgement_or_fragment":
            return DialogueTurnResponse(
                message="Sure, go ahead whenever you're ready to explain the GIL.",
                response_type="clarification",
                next_action="follow_up",
                evaluation_notes="Short ack prompt.",
            )
        if kwargs["current_question"].sequence_number == 1 and kwargs.get("allow_follow_up"):
            return DialogueTurnResponse(
                message="Follow-up on GIL: what about multiprocessing?",
                response_type="follow_up",
                next_action="follow_up",
                evaluation_notes="Genuine follow-up.",
            )
        return DialogueTurnResponse(
            message="Great, moving to Question 2: How do you optimize N+1 queries in Django?",
            response_type="question",
            next_action="continue",
            evaluation_notes="Advancing to Q2.",
        )

    def _send_turn(text: str):
        entry = TranscriptProcessingService.ingest_transcript_event(
            interview=interview,
            bot_id="bot_d11_1",
            transcript_text=text,
            speaker_name=candidate.full_name,
        )
        assert entry is not None
        TranscriptProcessingService.process_candidate_turn(str(interview.id), entry.id)

    with patch("interviews.services.dialogue_service.NemotronDialogueService.generate_dialogue_turn", side_effect=fake_dialogue), \
         patch("integrations.speech.factory.SpeechProviderFactory.get_tts_provider", return_value=mock_tts), \
         patch("interviews.services.meetstream_service.TranscriptProcessingService.stream_tts_audio_to_meet", return_value=True), \
         patch("interviews.services.meetstream_service.TranscriptProcessingService.is_interview_terminal_by_id", return_value=False), \
         patch("evaluations.tasks.generate_evaluation_task.delay"):

        # 1. Single "OK" ack -> follow_up_count remains 0
        _send_turn("OK")
        assert recorded_calls[-1]["q_seq"] == 1
        assert recorded_calls[-1]["follow_up_count"] == 0

        # 2. Repeated short acks -> follow_up_count still 0
        _send_turn("Mhm")
        assert recorded_calls[-1]["follow_up_count"] == 0
        _send_turn("Got you")
        assert recorded_calls[-1]["follow_up_count"] == 0

        # 3. Empty/filler fragment -> still 0
        _send_turn("um")
        assert recorded_calls[-1]["follow_up_count"] == 0

        # 4. First substantive answer -> sees follow_up_count == 0, allows follow-up 1
        _send_turn("The GIL ensures only one thread executes Python bytecode at a time.")
        assert recorded_calls[-1]["q_seq"] == 1
        assert recorded_calls[-1]["follow_up_count"] == 0
        assert recorded_calls[-1]["allow_follow_up"] is True

        # 5. Second substantive answer -> sees follow_up_count == 1, allows follow-up 2
        _send_turn("Multiprocessing avoids the GIL by using separate memory spaces.")
        assert recorded_calls[-1]["q_seq"] == 1
        assert recorded_calls[-1]["follow_up_count"] == 1
        assert recorded_calls[-1]["allow_follow_up"] is True

        # 6. Third substantive answer -> follow_up_count == 2, 3rd follow-up blocked (allow_follow_up=False), advances to Q2
        _send_turn("I/O-bound threads release the GIL during blocking syscalls.")
        assert recorded_calls[-1]["q_seq"] == 1
        assert recorded_calls[-1]["follow_up_count"] == 2
        assert recorded_calls[-1]["allow_follow_up"] is False

        # 7. Next turn is evaluated against Q2 with fresh follow_up_count == 0
        _send_turn("We use select_related and prefetch_related to prevent N+1 queries.")
        assert recorded_calls[-1]["q_seq"] == 2
        assert recorded_calls[-1]["follow_up_count"] == 0


def test_genuine_clarification_on_substantive_answer_and_skip_accounting():
    _, _, _, interview = _create_day11_interview("fu_clar")

    # Empty transcript fragment event (next_action='follow_up', intent='acknowledgement_or_fragment') -> 0
    InterviewEvent.objects.create(
        interview=interview,
        idempotency_key="evt_empty_frag",
        event_type="live_ai_turn",
        processing_status=InterviewEvent.STATUS_PROCESSED,
        payload={
            "question_sequence": 1,
            "candidate_intent": "acknowledgement_or_fragment",
            "response_type": "clarification",
            "next_action": "follow_up",
            "audio_delivered": True,
        },
    )
    prog = TranscriptProcessingService._build_question_progression_state(interview)
    assert prog["follow_up_counts"].get(1, 0) == 0

    # Genuine clarification on substantive answer -> increments count to 1
    InterviewEvent.objects.create(
        interview=interview,
        idempotency_key="evt_genuine_clar",
        event_type="live_ai_turn",
        processing_status=InterviewEvent.STATUS_PROCESSED,
        payload={
            "question_sequence": 1,
            "candidate_intent": "substantive_answer",
            "response_type": "clarification",
            "next_action": "follow_up",
            "audio_delivered": True,
        },
    )
    prog = TranscriptProcessingService._build_question_progression_state(interview)
    assert prog["follow_up_counts"].get(1, 0) == 1

    # Genuine follow_up on substantive answer -> increments count to 2
    InterviewEvent.objects.create(
        interview=interview,
        idempotency_key="evt_genuine_fu",
        event_type="live_ai_turn",
        processing_status=InterviewEvent.STATUS_PROCESSED,
        payload={
            "question_sequence": 1,
            "candidate_intent": "substantive_answer",
            "response_type": "follow_up",
            "next_action": "follow_up",
            "audio_delivered": True,
        },
    )
    prog = TranscriptProcessingService._build_question_progression_state(interview)
    assert prog["follow_up_counts"].get(1, 0) == 2

    # Skip transition from Q1 -> Q2 (response_type='question', candidate_intent='skip_or_advance')
    # must retire Q1 without burning Q2's follow-up budget!
    InterviewEvent.objects.create(
        interview=interview,
        idempotency_key="evt_skip_q1",
        event_type="live_ai_turn",
        processing_status=InterviewEvent.STATUS_PROCESSED,
        payload={
            "retired_question_sequence": 1,
            "question_sequence": 2,
            "candidate_intent": "skip_or_advance",
            "response_type": "question",
            "next_action": "follow_up",
            "audio_delivered": True,
        },
    )
    prog = TranscriptProcessingService._build_question_progression_state(interview)
    assert 1 in prog["asked_seqs"]
    assert prog["unasked"][0].sequence_number == 2
    assert prog["follow_up_counts"].get(2, 0) == 0


# =============================================================================
# PART 2: Safe Interrupted-Dispatch Recovery Tests
# =============================================================================


def test_interrupted_dispatch_detection_safety_and_non_mutation():
    now = timezone.now()

    # 1. Stale calling interview with no bot ID (updated 10 minutes ago)
    _, _, _, stale_iv = _create_day11_interview(
        "stale", status=Interview.STATUS_SCHEDULED, bot_status="calling", bot_id=None
    )
    stale_iv.meetstream_webhook_token = "super_secret_webhook_token_12345"
    stale_iv.save(update_fields=["meetstream_webhook_token"])
    Interview.objects.filter(id=stale_iv.id).update(updated_at=now - timedelta(minutes=10))
    stale_iv.refresh_from_db()

    # 2. Recent calling interview with no bot ID (updated 30 seconds ago)
    _, _, _, recent_iv = _create_day11_interview(
        "recent", status=Interview.STATUS_SCHEDULED, bot_status="calling", bot_id=""
    )
    Interview.objects.filter(id=recent_iv.id).update(updated_at=now - timedelta(seconds=30))
    recent_iv.refresh_from_db()

    # 3. Normal active calling interview WITH existing bot ID (must NOT be flagged as missing-ID)
    _, _, _, active_iv = _create_day11_interview(
        "active", status=Interview.STATUS_SCHEDULED, bot_status="calling", bot_id="bot_valid_999"
    )
    Interview.objects.filter(id=active_iv.id).update(updated_at=now - timedelta(minutes=20))

    with patch("integrations.meetstream.client.MeetStreamClient") as mock_client, \
         patch("celery.app.task.Task.apply_async") as mock_celery:
        report = detect_interrupted_dispatches(stale_after_seconds=300, record_audit_event=True, now=now)

    # No provider calls or Celery tasks created
    mock_client.assert_not_called()
    mock_celery.assert_not_called()

    stale_ids = [item["interview_id"] for item in report["stale_manual_reconciliation_required"]]
    recent_ids = [item["interview_id"] for item in report["recent"]]

    assert str(stale_iv.id) in stale_ids
    assert str(recent_iv.id) in recent_ids
    assert str(active_iv.id) not in stale_ids
    assert str(active_iv.id) not in recent_ids

    # Ensure webhook token is never exposed in report or audit event
    serialized_report = json.dumps(report)
    assert "super_secret_webhook_token_12345" not in serialized_report

    # Interview record was NOT modified or reset to idle
    stale_iv.refresh_from_db()
    assert stale_iv.bot_status == "calling"
    assert stale_iv.meetstream_bot_id is None
    assert stale_iv.status == Interview.STATUS_SCHEDULED

    # Audit event created idempotently
    audit_events = InterviewEvent.objects.filter(
        interview=stale_iv,
        event_type="dispatch_manual_reconciliation_required",
    )
    assert audit_events.count() == 1
    assert "super_secret_webhook_token_12345" not in json.dumps(audit_events.first().payload)

    # Subsequent dispatch attempt remains blocked
    ok, _, msg = validate_interview_for_dispatch(str(stale_iv.id))
    assert ok is False
    assert "active dispatch" in msg.lower()

    args = MagicMock()
    args.interview_id = str(stale_iv.id)
    args.meet_url = "https://meet.google.com/abc-defg-hij"
    args.public_base_url = "https://tunnel.example.com"
    args.bot_name = "AI Interviewer"
    args.tts_provider = None
    args.live = True
    args.confirm_yes = True

    with patch("scripts.meetstream_test_dispatch.MeetStreamClient") as mock_dispatch_client, \
         patch.dict(os.environ, {"MEETSTREAM_API_KEY": "ms_key", "NVIDIA_API_KEY": "nv_key"}):
        exit_code = run_dispatch(args)
    assert exit_code == 1
    mock_dispatch_client.assert_not_called()


def test_reconcile_active_meetstream_bots_runs_interrupted_dispatch_detection_without_calling_provider():
    now = timezone.now()
    _, _, _, stale_iv = _create_day11_interview(
        "rec_stale", status=Interview.STATUS_SCHEDULED, bot_status="calling", bot_id=None
    )
    Interview.objects.filter(id=stale_iv.id).update(updated_at=now - timedelta(minutes=15))

    with patch("integrations.meetstream.client.MeetStreamClient") as mock_client:
        reconcile_active_meetstream_bots()

    mock_client.return_value.get_bot_status.assert_not_called()
    stale_iv.refresh_from_db()
    assert stale_iv.bot_status == "calling"
    assert stale_iv.meetstream_bot_id is None
    assert InterviewEvent.objects.filter(
        interview=stale_iv,
        event_type="dispatch_manual_reconciliation_required",
    ).exists()


# =============================================================================
# PART 3: Evaluation-Task Failure and Retry Verification Tests
# =============================================================================


def _create_completed_interview_for_eval(suffix="ev1"):
    _, _, _, interview = _create_day11_interview(
        suffix, status=Interview.STATUS_COMPLETED, bot_status="done", bot_id=f"bot_{suffix}"
    )
    TranscriptEntry.objects.create(
        interview=interview,
        sequence_number=1,
        speaker=TranscriptEntry.SPEAKER_AI,
        text="Explain Python's GIL.",
        timestamp=timezone.now(),
    )
    TranscriptEntry.objects.create(
        interview=interview,
        sequence_number=2,
        speaker=TranscriptEntry.SPEAKER_CANDIDATE,
        text="The GIL serializes bytecode execution per Python process.",
        timestamp=timezone.now(),
    )
    return interview


def test_evaluation_timeout_and_soft_time_limit_preserve_completed_interview():
    iv_timeout = _create_completed_interview_for_eval("to")
    with patch(
        "evaluations.services.evaluation_service.requests.Session.post",
        side_effect=requests.Timeout("Simulated NVIDIA timeout"),
    ), patch.dict(os.environ, {"NVIDIA_API_KEY": "nvapi-test-key"}):
        # Exhaust retries -> marks failed
        with patch.object(generate_evaluation_task, "max_retries", 0):
            generate_evaluation_task(str(iv_timeout.id))

    iv_timeout.refresh_from_db()
    assert iv_timeout.status == Interview.STATUS_COMPLETED
    eval_obj = EvaluationResult.objects.get(interview=iv_timeout)
    assert eval_obj.evaluation_status == EvaluationResult.EVAL_STATUS_FAILED

    # SoftTimeLimitExceeded also marks failed safely without altering Interview.status
    iv_soft = _create_completed_interview_for_eval("stl")
    with patch(
        "evaluations.services.evaluation_service.EvaluationService.evaluate_interview",
        side_effect=SoftTimeLimitExceeded(),
    ):
        generate_evaluation_task(str(iv_soft.id))

    iv_soft.refresh_from_db()
    assert iv_soft.status == Interview.STATUS_COMPLETED
    eval_soft = EvaluationResult.objects.get(interview=iv_soft)
    assert eval_soft.evaluation_status == EvaluationResult.EVAL_STATUS_FAILED


def test_evaluation_failed_retry_succeeds_without_duplicates_and_processing_guards_concurrent_run():
    interview = _create_completed_interview_for_eval("retry")
    EvaluationResult.objects.create(
        interview=interview,
        evaluation_status=EvaluationResult.EVAL_STATUS_FAILED,
        error_message="Previous transient failure",
    )

    mock_resp = MagicMock(status_code=200)
    mock_resp.json.return_value = {
        "choices": [{
            "message": {
                "content": json.dumps({
                    "overall_score": 88.0,
                    "competency_scores": {"Python": 88.0},
                    "strengths": ["Clear GIL explanation."],
                    "improvement_areas": ["Mention asyncio."],
                    "evidence_summary": "Strong answer.",
                    "evaluation_completeness": "complete",
                })
            }
        }]
    }

    with patch("evaluations.services.evaluation_service.requests.Session.post", return_value=mock_resp) as mock_post, \
         patch.dict(os.environ, {"NVIDIA_API_KEY": "nvapi-test-key"}):
        generate_evaluation_task(str(interview.id))
        assert mock_post.call_count == 1

        # Second call when already COMPLETED is skipped
        generate_evaluation_task(str(interview.id))
        assert mock_post.call_count == 1

    assert EvaluationResult.objects.filter(interview=interview).count() == 1
    eval_obj = EvaluationResult.objects.get(interview=interview)
    assert eval_obj.evaluation_status == EvaluationResult.EVAL_STATUS_COMPLETED
    assert eval_obj.overall_score == 88.0

    # Concurrent invocation (retries=0) while PROCESSING skips cleanly
    iv_proc = _create_completed_interview_for_eval("proc")
    EvaluationResult.objects.create(
        interview=iv_proc,
        evaluation_status=EvaluationResult.EVAL_STATUS_PROCESSING,
    )
    with patch("evaluations.services.evaluation_service.EvaluationService.evaluate_interview") as mock_eval:
        generate_evaluation_task(str(iv_proc.id))
    mock_eval.assert_not_called()
