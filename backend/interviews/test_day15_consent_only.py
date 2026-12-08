from unittest.mock import patch

import pytest
from django.contrib.auth import get_user_model
from django.utils import timezone
from rest_framework.test import APIClient

from candidates.models import Candidate
from interviews.models import CandidateInterviewAccessToken, Interview, InterviewQuestion
from jobs.models import Job
from scripts.meetstream_test_dispatch import validate_interview_for_dispatch

User = get_user_model()

pytestmark = pytest.mark.django_db


def _make_consent_interview(suffix="1", status=Interview.STATUS_SCHEDULED, plan_mode=None, meeting_url=None):
    recruiter = User.objects.create_user(
        email=f"rec_d15_{suffix}@example.com",
        password="TestPassword123!",
    )
    candidate = Candidate.objects.create(
        full_name=f"Consent Candidate {suffix}",
        email=f"cand_d15_{suffix}@example.com",
        consent_status=Candidate.CONSENT_PENDING,
        created_by=recruiter,
    )
    job = Job.objects.create(
        title="Python Backend Developer",
        description="Python and Django",
        created_by=recruiter,
    )
    plan_data = {
        "introduction": "Welcome to your interview.",
        "closing_statement": "Thank you and goodbye.",
    }
    if plan_mode:
        plan_data["mode"] = plan_mode

    interview = Interview.objects.create(
        candidate=candidate,
        job=job,
        created_by=recruiter,
        status=status,
        meeting_url=meeting_url,
        duration_limit_seconds=600,
        plan_data=plan_data,
    )
    InterviewQuestion.objects.create(
        interview=interview,
        sequence_number=1,
        question_text="What is the difference between a list and a tuple in Python?",
    )
    _, raw_token = CandidateInterviewAccessToken.create_token(interview, valid_hours=24)
    return recruiter, candidate, interview, raw_token


def test_meetstream_session_flags_consent_only_and_records_consent_without_starting():
    _, candidate, interview, raw_token = _make_consent_interview(
        "ms", status=Interview.STATUS_SCHEDULED, plan_mode="ai_voice"
    )
    client = APIClient()

    # 1. Session reports meetstream / consent_only=True
    sess_resp = client.get("/api/v1/candidate/session/", HTTP_X_CANDIDATE_TOKEN=raw_token)
    assert sess_resp.status_code == 200
    assert sess_resp.data["interview_mode"] == "meetstream"
    assert sess_resp.data["consent_only"] is True
    assert "immediately discarded" not in sess_resp.data["disclosure"]["audio_retention"].lower()

    # 2. Granting consent persists granted + timestamp + method without starting interview
    with patch("interviews.candidate_views.CandidateStartInterviewView.post") as mock_start_view:
        consent_resp = client.post(
            "/api/v1/candidate/consent/",
            {"consent_granted": True, "consent_method": "Candidate Web Portal Consent Form (MeetStream)"},
            format="json",
            HTTP_X_CANDIDATE_TOKEN=raw_token,
        )
    assert consent_resp.status_code == 200
    mock_start_view.assert_not_called()

    candidate.refresh_from_db()
    interview.refresh_from_db()
    assert candidate.consent_status == Candidate.CONSENT_GRANTED
    assert candidate.consent_recorded_at is not None
    assert candidate.consent_method == "Candidate Web Portal Consent Form (MeetStream)"
    assert interview.status == Interview.STATUS_SCHEDULED  # NOT in_progress


def test_browser_portal_session_preserves_existing_start_workflow():
    _, candidate, interview, raw_token = _make_consent_interview(
        "bp", status=Interview.STATUS_SCHEDULED, plan_mode=None, meeting_url=None
    )
    client = APIClient()

    sess_resp = client.get("/api/v1/candidate/session/", HTTP_X_CANDIDATE_TOKEN=raw_token)
    assert sess_resp.status_code == 200
    assert sess_resp.data["interview_mode"] == "browser_portal"
    assert sess_resp.data["consent_only"] is False

    consent_resp = client.post(
        "/api/v1/candidate/consent/",
        {"consent_granted": True, "consent_method": "Candidate Web Portal Form"},
        format="json",
        HTTP_X_CANDIDATE_TOKEN=raw_token,
    )
    assert consent_resp.status_code == 200

    start_resp = client.post(
        "/api/v1/candidate/start/",
        {},
        format="json",
        HTTP_X_CANDIDATE_TOKEN=raw_token,
    )
    assert start_resp.status_code == 200
    interview.refresh_from_db()
    assert interview.status == Interview.STATUS_IN_PROGRESS


def test_consent_security_rejections_cross_candidate_isolation_and_dispatch_block():
    _, cand_a, iv_a, token_a = _make_consent_interview("a", plan_mode="ai_voice")
    _, cand_b, iv_b, _ = _make_consent_interview("b", plan_mode="ai_voice")
    client = APIClient()

    # 1. Missing or invalid token rejected
    assert client.post("/api/v1/candidate/consent/", {"consent_granted": True}, format="json").status_code == 401
    assert client.post(
        "/api/v1/candidate/consent/",
        {"consent_granted": True},
        format="json",
        HTTP_X_CANDIDATE_TOKEN="invalid-token-123",
    ).status_code == 401

    # 2. Declined consent does not grant consent
    declined = client.post(
        "/api/v1/candidate/consent/",
        {"consent_granted": False},
        format="json",
        HTTP_X_CANDIDATE_TOKEN=token_a,
    )
    assert declined.status_code == 400
    cand_a.refresh_from_db()
    assert cand_a.consent_status == Candidate.CONSENT_PENDING
    assert cand_a.consent_recorded_at is None

    # 3. Dispatch blocked while pending
    ok_pend, _, _ = validate_interview_for_dispatch(str(iv_a.id))
    assert ok_pend is False

    # 4. Submitting with token_a cannot affect cand_b even if extra candidate/interview IDs are passed
    resp_cross = client.post(
        "/api/v1/candidate/consent/",
        {
            "consent_granted": True,
            "candidate_id": str(cand_b.id),
            "interview_id": str(iv_b.id),
        },
        format="json",
        HTTP_X_CANDIDATE_TOKEN=token_a,
    )
    assert resp_cross.status_code == 200
    cand_b.refresh_from_db()
    assert cand_b.consent_status == Candidate.CONSENT_PENDING

    # 5. Withdrawn consent blocks dispatch
    cand_b.consent_status = Candidate.CONSENT_WITHDRAWN
    cand_b.consent_recorded_at = timezone.now()
    cand_b.save(update_fields=["consent_status", "consent_recorded_at"])
    ok_wd, _, _ = validate_interview_for_dispatch(str(iv_b.id))
    assert ok_wd is False


def test_meetstream_portal_start_and_turn_submission_blocked():
    _, candidate, interview, raw_token = _make_consent_interview(
        "ms_block", status=Interview.STATUS_SCHEDULED, plan_mode="ai_voice"
    )
    candidate.consent_status = Candidate.CONSENT_GRANTED
    candidate.consent_recorded_at = timezone.now()
    candidate.consent_method = "Candidate Web Portal Consent Form (MeetStream)"
    candidate.save(update_fields=["consent_status", "consent_recorded_at", "consent_method"])

    client = APIClient()

    # 1. /candidate/start/ must be blocked for MeetStream even with granted consent & questions
    with patch("interviews.candidate_views.InterviewOrchestrationService.start_interview") as mock_start:
        start_resp = client.post(
            "/api/v1/candidate/start/",
            {},
            format="json",
            HTTP_X_CANDIDATE_TOKEN=raw_token,
        )
    assert start_resp.status_code == 400
    assert start_resp.data["error_code"] == "MEETSTREAM_PORTAL_DISABLED"
    mock_start.assert_not_called()
    interview.refresh_from_db()
    assert interview.status == Interview.STATUS_SCHEDULED

    # 2. /candidate/submit-turn/ must be blocked for MeetStream without creating transcripts or calling STT/orchestrator
    interview.status = Interview.STATUS_IN_PROGRESS
    interview.save(update_fields=["status"])
    with patch("interviews.candidate_views.SpeechProviderFactory.get_stt_provider") as mock_stt, patch(
        "interviews.candidate_views.InterviewOrchestrationService.advance_question"
    ) as mock_advance:
        turn_resp = client.post(
            "/api/v1/candidate/submit-turn/",
            {"simulated_text": "My answer"},
            format="json",
            HTTP_X_CANDIDATE_TOKEN=raw_token,
        )
    assert turn_resp.status_code == 400
    assert turn_resp.data["error_code"] == "MEETSTREAM_PORTAL_DISABLED"
    mock_stt.assert_not_called()
    mock_advance.assert_not_called()
    assert interview.transcripts.count() == 0


def test_browser_portal_turn_submission_preserved():
    _, candidate, interview, raw_token = _make_consent_interview(
        "bp_turn", status=Interview.STATUS_SCHEDULED, plan_mode=None, meeting_url=None
    )
    client = APIClient()

    assert (
        client.post(
            "/api/v1/candidate/consent/",
            {"consent_granted": True},
            format="json",
            HTTP_X_CANDIDATE_TOKEN=raw_token,
        ).status_code
        == 200
    )
    candidate.refresh_from_db()
    assert candidate.consent_method == "Candidate Web Portal Checkbox"

    assert (
        client.post(
            "/api/v1/candidate/start/",
            {},
            format="json",
            HTTP_X_CANDIDATE_TOKEN=raw_token,
        ).status_code
        == 200
    )

    with patch(
        "interviews.candidate_views.InterviewOrchestrationService.advance_question",
        return_value={"status": "in_progress"},
    ) as mock_advance:
        turn_resp = client.post(
            "/api/v1/candidate/submit-turn/",
            {"simulated_text": "Lists are mutable and tuples are immutable."},
            format="json",
            HTTP_X_CANDIDATE_TOKEN=raw_token,
        )
    assert turn_resp.status_code == 200
    assert turn_resp.data["candidate_transcript"] == "Lists are mutable and tuples are immutable."
    mock_advance.assert_called_once()


def test_consent_method_normalization_and_dispatch_validation():
    _, cand_ms, iv_ms, tok_ms = _make_consent_interview(
        "norm_ms", status=Interview.STATUS_SCHEDULED, plan_mode="ai_voice"
    )
    client = APIClient()

    # 1. Explicit empty string rejected and does not persist consent
    resp_empty = client.post(
        "/api/v1/candidate/consent/",
        {"consent_granted": True, "consent_method": ""},
        format="json",
        HTTP_X_CANDIDATE_TOKEN=tok_ms,
    )
    assert resp_empty.status_code == 400
    assert resp_empty.data["error_code"] == "INVALID_CONSENT_METHOD"
    cand_ms.refresh_from_db()
    assert cand_ms.consent_status == Candidate.CONSENT_PENDING

    # 2. Whitespace-only string rejected and does not persist consent
    resp_ws = client.post(
        "/api/v1/candidate/consent/",
        {"consent_granted": True, "consent_method": "   \t\n  "},
        format="json",
        HTTP_X_CANDIDATE_TOKEN=tok_ms,
    )
    assert resp_ws.status_code == 400
    assert resp_ws.data["error_code"] == "INVALID_CONSENT_METHOD"
    cand_ms.refresh_from_db()
    assert cand_ms.consent_status == Candidate.CONSENT_PENDING

    # 3. Valid method with surrounding whitespace is stripped and persisted
    resp_trim = client.post(
        "/api/v1/candidate/consent/",
        {"consent_granted": True, "consent_method": "  Candidate Web Portal Consent Form (MeetStream)  "},
        format="json",
        HTTP_X_CANDIDATE_TOKEN=tok_ms,
    )
    assert resp_trim.status_code == 200
    cand_ms.refresh_from_db()
    assert cand_ms.consent_status == Candidate.CONSENT_GRANTED
    assert cand_ms.consent_method == "Candidate Web Portal Consent Form (MeetStream)"

    # 4. Dispatch validation checks timestamp + non-blank consent_method
    ok_valid, _, _ = validate_interview_for_dispatch(str(iv_ms.id))
    assert ok_valid is True

    # Missing timestamp fails
    saved_ts = cand_ms.consent_recorded_at
    cand_ms.consent_recorded_at = None
    cand_ms.save(update_fields=["consent_recorded_at"])
    ok_no_ts, _, _ = validate_interview_for_dispatch(str(iv_ms.id))
    assert ok_no_ts is False

    # Restore timestamp; empty method fails
    cand_ms.consent_recorded_at = saved_ts
    cand_ms.consent_method = ""
    cand_ms.save(update_fields=["consent_recorded_at", "consent_method"])
    ok_empty_m, _, _ = validate_interview_for_dispatch(str(iv_ms.id))
    assert ok_empty_m is False

    # Whitespace-only method fails
    cand_ms.consent_method = "   "
    cand_ms.save(update_fields=["consent_method"])
    ok_ws_m, _, _ = validate_interview_for_dispatch(str(iv_ms.id))
    assert ok_ws_m is False

    # 5. Omitted consent_method on MeetStream falls back truthfully
    _, cand_om, _, tok_om = _make_consent_interview(
        "omit_ms", status=Interview.STATUS_SCHEDULED, plan_mode="ai_voice"
    )
    resp_omit = client.post(
        "/api/v1/candidate/consent/",
        {"consent_granted": True},
        format="json",
        HTTP_X_CANDIDATE_TOKEN=tok_om,
    )
    assert resp_omit.status_code == 200
    cand_om.refresh_from_db()
    assert cand_om.consent_method == "Candidate Web Portal Consent Form (MeetStream)"
