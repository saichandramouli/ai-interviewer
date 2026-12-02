import os
import uuid
import pytest
from unittest.mock import MagicMock, patch
from django.conf import settings
from django.utils import timezone

from accounts.models import User
from interviews.models import Interview, InterviewQuestion
from candidates.models import Candidate
from jobs.models import Job
from scripts.meetstream_test_dispatch import (
    validate_google_meet_url,
    validate_interview_for_dispatch,
    validate_interview_obj_for_dispatch,
    validate_configuration,
    construct_dispatch_payload,
    sanitize_dispatch_payload,
    redact_secrets,
    run_dispatch,
)

@pytest.fixture
def recruiter_user(db):
    return User.objects.create_user(
        email="test_recruiter@people-prime.com",
        password="TestPassword123!",
        is_active=True,
    )

@pytest.fixture
def mock_interview_setup(db, recruiter_user):
    candidate = Candidate.objects.create(
        full_name="Alice Candidate",
        email="alice@example.com",
        consent_status=Candidate.CONSENT_GRANTED,
        consent_recorded_at=timezone.now(),
        consent_method="web_form",
        created_by=recruiter_user,
    )
    job = Job.objects.create(
        title="Full Stack Engineer",
        description="Build Python and React applications.",
        created_by=recruiter_user,
    )
    interview = Interview.objects.create(
        candidate=candidate,
        job=job,
        created_by=recruiter_user,
        status=Interview.STATUS_SCHEDULED,
        bot_status="idle",
        plan_data={
            "introduction": "Hello, welcome to your technical interview.",
            "closing_statement": "Thank you for your time today. Goodbye.",
        },
    )
    # Add a question
    InterviewQuestion.objects.create(
        interview=interview,
        sequence_number=1,
        question_text="Tell me about your Python background.",
    )
    return interview

def test_google_meet_url_validation():
    # Valid
    ok, _ = validate_google_meet_url("https://meet.google.com/abc-defg-hij")
    assert ok is True

    # Invalid scheme
    ok, msg = validate_google_meet_url("http://meet.google.com/abc-defg-hij")
    assert ok is False
    assert "HTTPS" in msg

    # Invalid host
    ok, msg = validate_google_meet_url("https://malicious.com/abc-defg-hij")
    assert ok is False
    assert "meet.google.com" in msg

    # Empty path
    ok, msg = validate_google_meet_url("https://meet.google.com/")
    assert ok is False

    # Invalid room code format
    ok, msg = validate_google_meet_url("https://meet.google.com/invalid_code_here")
    assert ok is False

def test_interview_validation_not_found(db):
    fake_id = str(uuid.uuid4())
    ok, int_obj, msg = validate_interview_for_dispatch(fake_id)
    assert ok is False
    assert "not found" in msg

def test_interview_validation_completed_rejected(mock_interview_setup):
    mock_interview_setup.status = Interview.STATUS_COMPLETED
    mock_interview_setup.save()
    ok, _, msg = validate_interview_for_dispatch(str(mock_interview_setup.id))
    assert ok is False
    assert "scheduled" in msg.lower()

def test_interview_validation_active_bot_rejected(mock_interview_setup):
    mock_interview_setup.meetstream_bot_id = "bot_12345"
    mock_interview_setup.bot_status = "calling"
    mock_interview_setup.save()
    ok, _, msg = validate_interview_for_dispatch(str(mock_interview_setup.id))
    assert ok is False
    assert "bot id" in msg.lower() or "active" in msg.lower()

def test_configuration_validation():
    with patch.dict(os.environ, {"MEETSTREAM_API_KEY": "ms_test_key", "NVIDIA_API_KEY": "nv_test_key"}):
        with patch.object(settings, "MEETSTREAM_API_KEY", "ms_test_key"):
            ok, summary, _ = validate_configuration("https://my-tunnel.ngrok-free.app")
            assert ok is True
            assert summary["meetstream_api_key_configured"] is True
            assert summary["nvidia_api_key_configured"] is True

def test_configuration_missing_key_rejected():
    with patch.dict(os.environ, {"MEETSTREAM_API_KEY": "", "NVIDIA_API_KEY": ""}):
        with patch.object(settings, "MEETSTREAM_API_KEY", ""):
            ok, _, msg = validate_configuration("https://my-tunnel.ngrok-free.app")
            assert ok is False
            assert "MEETSTREAM_API_KEY" in msg

def test_dry_run_default_makes_no_external_calls(mock_interview_setup):
    args = MagicMock()
    args.interview_id = str(mock_interview_setup.id)
    args.meet_url = "https://meet.google.com/abc-defg-hij"
    args.public_base_url = "https://tunnel.example.com"
    args.bot_name = "AI Interviewer"
    args.tts_provider = None
    args.live = False  # Dry-run
    args.confirm_yes = False

    with patch("integrations.meetstream.client.MeetStreamClient.create_bot_with_live_transcription") as mock_create_bot:
        with patch.dict(os.environ, {"MEETSTREAM_API_KEY": "ms_key", "NVIDIA_API_KEY": "nv_key"}), \
             patch.object(settings, "MEETSTREAM_API_KEY", "ms_key"):
            code = run_dispatch(args)

    assert code == 0
    assert not mock_create_bot.called

    # Verify database was NOT modified
    mock_interview_setup.refresh_from_db()
    assert mock_interview_setup.bot_status == "idle"
    assert mock_interview_setup.meetstream_bot_id is None

def test_live_dispatch_requires_confirmation(mock_interview_setup):
    args = MagicMock()
    args.interview_id = str(mock_interview_setup.id)
    args.meet_url = "https://meet.google.com/abc-defg-hij"
    args.public_base_url = "https://tunnel.example.com"
    args.bot_name = "AI Interviewer"
    args.tts_provider = None
    args.live = True  # Live mode
    args.confirm_yes = False

    # Simulate user typing "no"
    with patch("builtins.input", return_value="no"), \
         patch("integrations.meetstream.client.MeetStreamClient.create_bot_with_live_transcription") as mock_create_bot, \
         patch.dict(os.environ, {"MEETSTREAM_API_KEY": "ms_key", "NVIDIA_API_KEY": "nv_key"}), \
         patch.object(settings, "MEETSTREAM_API_KEY", "ms_key"):
        code = run_dispatch(args)

    assert code == 0
    assert not mock_create_bot.called

def test_live_dispatch_mocked_success(mock_interview_setup):
    args = MagicMock()
    args.interview_id = str(mock_interview_setup.id)
    args.meet_url = "https://meet.google.com/abc-defg-hij"
    args.public_base_url = "https://tunnel.example.com"
    args.bot_name = "AI Interviewer"
    args.tts_provider = "nvidia_chatterbox"
    args.live = True
    args.confirm_yes = True

    mock_resp = {"bot_id": "bot_test_live_999", "status": "created"}

    with patch("integrations.meetstream.client.MeetStreamClient.create_bot_with_live_transcription", return_value=mock_resp) as mock_create_bot, \
         patch.dict(os.environ, {"MEETSTREAM_API_KEY": "ms_key", "NVIDIA_API_KEY": "nv_key"}), \
         patch.object(settings, "MEETSTREAM_API_KEY", "ms_key"):
        code = run_dispatch(args)

    assert code == 0
    assert mock_create_bot.called
    mock_interview_setup.refresh_from_db()
    assert mock_interview_setup.meetstream_bot_id == "bot_test_live_999"
    assert mock_interview_setup.bot_status == "calling"

def test_tts_provider_isolated_override():
    original_provider = settings.TTS_PROVIDER
    args = MagicMock()
    args.interview_id = str(uuid.uuid4())
    args.meet_url = "https://invalid-url"
    args.public_base_url = "https://tunnel.example.com"
    args.bot_name = "AI"
    args.tts_provider = "nvidia_chatterbox"
    args.live = False
    args.confirm_yes = False

    run_dispatch(args)
    # Check that settings.TTS_PROVIDER received the runtime override
    assert settings.TTS_PROVIDER == "nvidia_chatterbox"

    # Reset
    settings.TTS_PROVIDER = original_provider


def test_construct_dispatch_payload_includes_lifecycle_callback_url(mock_interview_setup):
    token = "tok_lifecycle_abc-123_xyz"
    payload = construct_dispatch_payload(
        interview=mock_interview_setup,
        meet_url="https://meet.google.com/abc-defg-hij",
        public_base_url="https://my-tunnel.ngrok-free.app/",
        token=token,
        bot_name="AI Technical Interviewer",
    )

    expected_transcript_url = (
        f"https://my-tunnel.ngrok-free.app/api/v1/interviews/meetstream/transcript/{mock_interview_setup.id}/{token}/"
    )
    expected_callback_url = (
        f"https://my-tunnel.ngrok-free.app/api/v1/interviews/meetstream/events/{mock_interview_setup.id}/{token}/"
    )
    expected_ws_url = f"wss://my-tunnel.ngrok-free.app/meetstream/control/{mock_interview_setup.id}/{token}/"

    assert payload["live_transcription_required"]["webhook_url"] == expected_transcript_url
    assert payload["callback_url"] == expected_callback_url
    assert payload["socket_connection_url"]["websocket_url"] == expected_ws_url


def test_live_dispatch_passes_callback_url_to_client(mock_interview_setup):
    args = MagicMock()
    args.interview_id = str(mock_interview_setup.id)
    args.meet_url = "https://meet.google.com/abc-defg-hij"
    args.public_base_url = "https://tunnel.example.com"
    args.bot_name = "AI Interviewer"
    args.tts_provider = None
    args.live = True
    args.confirm_yes = True

    with patch("integrations.meetstream.client.MeetStreamClient.create_bot_with_live_transcription", return_value={"bot_id": "bot_cb_1"}) as mock_create_bot, \
         patch.dict(os.environ, {"MEETSTREAM_API_KEY": "ms_key_123456", "NVIDIA_API_KEY": "nv_key_123456"}), \
         patch.object(settings, "MEETSTREAM_API_KEY", "ms_key_123456"):
        code = run_dispatch(args)

    assert code == 0
    call_kwargs = mock_create_bot.call_args.kwargs
    assert call_kwargs["callback_url"].startswith("https://tunnel.example.com/api/v1/interviews/meetstream/events/")
    assert call_kwargs["webhook_url"].startswith("https://tunnel.example.com/api/v1/interviews/meetstream/transcript/")
    assert call_kwargs["socket_url"].startswith("wss://tunnel.example.com/meetstream/control/")


def test_generalized_token_and_secret_redaction(mock_interview_setup):
    hex_tok = "a" * 48
    prefixed_tok = "tok_test_greeting_123"
    hyphen_tok = "custom-token_with-mixed99"

    for tok in (hex_tok, prefixed_tok, hyphen_tok):
        payload = construct_dispatch_payload(
            interview=mock_interview_setup,
            meet_url="https://meet.google.com/abc-defg-hij",
            public_base_url="https://my-tunnel.ngrok-free.app",
            token=tok,
        )
        sanitized = sanitize_dispatch_payload(payload, known_token=tok)

        t_url = sanitized["live_transcription_required"]["webhook_url"]
        c_url = sanitized["callback_url"]
        w_url = sanitized["socket_connection_url"]["websocket_url"]

        assert tok not in t_url
        assert tok not in c_url
        assert tok not in w_url
        assert str(mock_interview_setup.id) in t_url
        assert str(mock_interview_setup.id) in c_url
        assert str(mock_interview_setup.id) in w_url
        assert "[REDACTED_TOKEN]" in t_url
        assert "[REDACTED_TOKEN]" in c_url
        assert "[REDACTED_TOKEN]" in w_url

    # Authorization header & API keys
    raw_err = (
        "HTTP 401 for Authorization: Token ms_secretKeyValue999 with "
        "NVIDIA key nvapi-superSecretKey12345 and Bearer jwtSecretToken98765 "
        f"on wss://tunnel.example.com/meetstream/control/{mock_interview_setup.id}/{hyphen_tok}/"
    )
    redacted_err = redact_secrets(raw_err, extra_secrets=[hyphen_tok])
    assert "ms_secretKeyValue999" not in redacted_err
    assert "nvapi-superSecretKey12345" not in redacted_err
    assert "jwtSecretToken98765" not in redacted_err
    assert hyphen_tok not in redacted_err
    assert "tunnel.example.com" in redacted_err


def test_configuration_rejects_missing_http_localhost_loopback_and_private_ips():
    with patch.dict(os.environ, {"MEETSTREAM_API_KEY": "ms_test_key", "NVIDIA_API_KEY": "nv_test_key"}), \
         patch.object(settings, "MEETSTREAM_API_KEY", "ms_test_key"):
        invalid_urls = [
            "",
            "   ",
            "http://my-tunnel.ngrok-free.app",
            "https://localhost:8000",
            "https://localhost:8001",
            "https://sub.localhost",
            "https://127.0.0.1:8001",
            "https://[::1]:8001",
            "https://10.0.0.12:8001",
            "https://172.16.0.5:8001",
            "https://192.168.1.50:8001",
        ]
        for bad_url in invalid_urls:
            ok, summary, msg = validate_configuration(bad_url)
            assert ok is False, f"Expected rejection for {bad_url!r}"
            assert summary == {}

        ok, summary, _ = validate_configuration("https://valid-tunnel.ngrok-free.app")
        assert ok is True
        assert summary["public_base_url"] == "https://valid-tunnel.ngrok-free.app"


def test_live_dispatch_missing_public_url_aborts_without_localhost_fallback(mock_interview_setup):
    args = MagicMock()
    args.interview_id = str(mock_interview_setup.id)
    args.meet_url = "https://meet.google.com/abc-defg-hij"
    args.public_base_url = None
    args.bot_name = "AI Interviewer"
    args.tts_provider = None
    args.live = True
    args.confirm_yes = True

    with patch.dict(os.environ, {"MEETSTREAM_API_KEY": "ms_key", "NVIDIA_API_KEY": "nv_key", "PUBLIC_BASE_URL": ""}), \
         patch.object(settings, "MEETSTREAM_API_KEY", "ms_key"), \
         patch("integrations.meetstream.client.MeetStreamClient.create_bot_with_live_transcription") as mock_create_bot:
        code = run_dispatch(args)

    assert code == 1
    assert not mock_create_bot.called
    mock_interview_setup.refresh_from_db()
    assert mock_interview_setup.bot_status == "idle"
    assert mock_interview_setup.meetstream_webhook_token is None


def test_interview_validation_rejects_failed_and_calling_states(mock_interview_setup):
    for bad_status in (
        Interview.STATUS_DRAFT,
        Interview.STATUS_CALLING,
        Interview.STATUS_IN_PROGRESS,
        Interview.STATUS_COMPLETED,
        Interview.STATUS_FAILED,
        Interview.STATUS_CANCELLED,
    ):
        mock_interview_setup.status = bad_status
        mock_interview_setup.save(update_fields=["status"])
        ok, _, msg = validate_interview_for_dispatch(str(mock_interview_setup.id))
        assert ok is False, f"Expected rejection for status={bad_status}"
        assert "scheduled" in msg.lower()


def test_interview_validation_passes_when_scheduled_with_full_requirements(mock_interview_setup):
    ok, int_obj, msg = validate_interview_for_dispatch(str(mock_interview_setup.id))
    assert ok is True
    assert int_obj.id == mock_interview_setup.id
    assert "eligible" in msg.lower()


def test_consent_enforcement_rules(mock_interview_setup):
    cand = mock_interview_setup.candidate

    # Pending consent rejected
    cand.consent_status = Candidate.CONSENT_PENDING
    cand.save(update_fields=["consent_status"])
    ok, _, msg = validate_interview_for_dispatch(str(mock_interview_setup.id))
    assert ok is False
    assert "consent" in msg.lower()

    # Withdrawn consent rejected
    cand.consent_status = Candidate.CONSENT_WITHDRAWN
    cand.save(update_fields=["consent_status"])
    ok, _, msg = validate_interview_for_dispatch(str(mock_interview_setup.id))
    assert ok is False
    assert "consent" in msg.lower()

    # Missing/blank consent rejected
    cand.consent_status = ""
    cand.save(update_fields=["consent_status"])
    ok, _, msg = validate_interview_for_dispatch(str(mock_interview_setup.id))
    assert ok is False
    assert "consent" in msg.lower()

    # Granted consent without consent_recorded_at rejected
    cand.consent_status = Candidate.CONSENT_GRANTED
    cand.consent_recorded_at = None
    cand.save(update_fields=["consent_status", "consent_recorded_at"])
    ok, _, msg = validate_interview_for_dispatch(str(mock_interview_setup.id))
    assert ok is False
    assert "consent_recorded_at" in msg


def test_interview_configuration_and_missing_relations_rejected(mock_interview_setup):
    # 1. No questions -> rejected
    mock_interview_setup.questions.all().delete()
    ok, _, msg = validate_interview_for_dispatch(str(mock_interview_setup.id))
    assert ok is False
    assert "question" in msg.lower()

    InterviewQuestion.objects.create(
        interview=mock_interview_setup,
        sequence_number=1,
        question_text="Describe Django ORM.",
    )

    # 2. Missing / blank introduction & closing_statement -> rejected
    for non_dict_plan in (None, "not-a-dict"):
        mock_interview_setup.plan_data = non_dict_plan
        ok, msg = validate_interview_obj_for_dispatch(mock_interview_setup)
        assert ok is False, f"Expected rejection for plan_data={non_dict_plan!r}"

    for bad_plan in (
        {},
        {"closing_statement": "Bye."},
        {"introduction": "   ", "closing_statement": "Bye."},
        {"introduction": "Hello."},
        {"introduction": "Hello.", "closing_statement": " \n "},
    ):
        mock_interview_setup.plan_data = bad_plan
        mock_interview_setup.save(update_fields=["plan_data"])
        ok, _, msg = validate_interview_for_dispatch(str(mock_interview_setup.id))
        assert ok is False, f"Expected rejection for plan_data={bad_plan!r}"

    # 3. Missing candidate or job handled safely without unhandled exception
    fake_no_cand = MagicMock(status=Interview.STATUS_SCHEDULED, candidate=None, job=mock_interview_setup.job)
    ok_c, msg_c = validate_interview_obj_for_dispatch(fake_no_cand)
    assert ok_c is False
    assert "candidate" in msg_c.lower()

    fake_no_job = MagicMock(
        status=Interview.STATUS_SCHEDULED,
        candidate=mock_interview_setup.candidate,
        job=None,
    )
    ok_j, msg_j = validate_interview_obj_for_dispatch(fake_no_job)
    assert ok_j is False
    assert "job" in msg_j.lower()


def test_duplicate_dispatch_guards_for_bot_id_and_bot_status(mock_interview_setup):
    # 1. Existing bot ID rejected even if bot_status is idle
    mock_interview_setup.meetstream_bot_id = "bot_existing_999"
    mock_interview_setup.bot_status = "idle"
    mock_interview_setup.save(update_fields=["meetstream_bot_id", "bot_status"])
    ok, _, msg = validate_interview_for_dispatch(str(mock_interview_setup.id))
    assert ok is False
    assert "bot id" in msg.lower()

    # 2. Active bot_status values rejected even when meetstream_bot_id is None
    mock_interview_setup.meetstream_bot_id = None
    for active_status in ("calling", "in_call", "active"):
        mock_interview_setup.bot_status = active_status
        mock_interview_setup.save(update_fields=["meetstream_bot_id", "bot_status"])
        ok, _, msg = validate_interview_for_dispatch(str(mock_interview_setup.id))
        assert ok is False, f"Expected rejection for bot_status={active_status}"
        assert "active dispatch" in msg.lower()


def test_atomic_revalidation_blocks_live_dispatch_when_state_changes_after_precheck(mock_interview_setup):
    args = MagicMock()
    args.interview_id = str(mock_interview_setup.id)
    args.meet_url = "https://meet.google.com/abc-defg-hij"
    args.public_base_url = "https://tunnel.example.com"
    args.bot_name = "AI Interviewer"
    args.tts_provider = None
    args.live = True
    args.confirm_yes = True

    orig_validator = validate_interview_for_dispatch

    def mutate_after_precheck(interview_id):
        ok, int_obj, msg = orig_validator(interview_id)
        assert ok is True
        # Simulate concurrent consent revocation or status change before locked pre-API check
        Candidate.objects.filter(id=int_obj.candidate_id).update(consent_status=Candidate.CONSENT_WITHDRAWN)
        return ok, int_obj, msg

    with patch("scripts.meetstream_test_dispatch.validate_interview_for_dispatch", side_effect=mutate_after_precheck), \
         patch("scripts.meetstream_test_dispatch.MeetStreamClient") as mock_client_cls, \
         patch.dict(os.environ, {"MEETSTREAM_API_KEY": "ms_key", "NVIDIA_API_KEY": "nv_key"}), \
         patch.object(settings, "MEETSTREAM_API_KEY", "ms_key"):
        code = run_dispatch(args)

    assert code == 1
    mock_client_cls.assert_not_called()

    # Also test second dispatch rejected when bot_status='calling' and meetstream_bot_id is still empty
    Candidate.objects.filter(id=mock_interview_setup.candidate_id).update(consent_status=Candidate.CONSENT_GRANTED)
    mock_interview_setup.bot_status = "calling"
    mock_interview_setup.meetstream_bot_id = None
    mock_interview_setup.save(update_fields=["bot_status", "meetstream_bot_id"])

    with patch("scripts.meetstream_test_dispatch.MeetStreamClient") as mock_client_cls, \
         patch.dict(os.environ, {"MEETSTREAM_API_KEY": "ms_key", "NVIDIA_API_KEY": "nv_key"}), \
         patch.object(settings, "MEETSTREAM_API_KEY", "ms_key"):
        code2 = run_dispatch(args)

    assert code2 == 1
    mock_client_cls.assert_not_called()


def test_dry_run_never_instantiates_client_writes_db_saves_token_or_enqueues_celery(mock_interview_setup, capsys):
    args = MagicMock()
    args.interview_id = str(mock_interview_setup.id)
    args.meet_url = "https://meet.google.com/abc-defg-hij"
    args.public_base_url = "https://tunnel.example.com"
    args.bot_name = "AI Interviewer"
    args.tts_provider = None
    args.live = False
    args.confirm_yes = False

    with patch("scripts.meetstream_test_dispatch.MeetStreamClient") as mock_client_cls, \
         patch("requests.Session.post") as mock_http_post, \
         patch("celery.app.task.Task.apply_async") as mock_celery_apply, \
         patch.dict(os.environ, {"MEETSTREAM_API_KEY": "ms_key", "NVIDIA_API_KEY": "nv_key"}), \
         patch.object(settings, "MEETSTREAM_API_KEY", "ms_key"):
        code = run_dispatch(args)

    assert code == 0
    mock_client_cls.assert_not_called()
    mock_http_post.assert_not_called()
    mock_celery_apply.assert_not_called()

    captured = capsys.readouterr().out
    assert "checks url syntax only" in captured.lower()

    mock_interview_setup.refresh_from_db()
    assert mock_interview_setup.bot_status == "idle"
    assert mock_interview_setup.meetstream_bot_id is None
    assert mock_interview_setup.meetstream_webhook_token is None
    assert mock_interview_setup.meeting_url is None
