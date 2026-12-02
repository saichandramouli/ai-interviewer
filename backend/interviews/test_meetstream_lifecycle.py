import pytest
from unittest.mock import patch, MagicMock
from django.utils import timezone
from rest_framework.test import APIClient
from interviews.models import Interview, InterviewQuestion, TranscriptEntry, InterviewEvent
from evaluations.models import EvaluationResult
from interviews.services.lifecycle_service import InterviewCompletionClassifier
from interviews.tasks import reconcile_active_meetstream_bots
from accounts.models import User
from candidates.models import Candidate
from jobs.models import Job

@pytest.fixture
def recruiter_user(db):
    return User.objects.create_user(
        email="recruiter@test.com",
        password="TestPassword123!",
        is_staff=False,
    )

@pytest.fixture
def candidate_and_job(db, recruiter_user):
    candidate = Candidate.objects.create(
        full_name="Jane Doe",
        email="jane.doe@example.com",
        created_by=recruiter_user,
    )
    job = Job.objects.create(
        title="Senior Python Engineer",
        description="Write Django and Python backends.",
        created_by=recruiter_user,
    )
    return candidate, job

@pytest.fixture
def test_interview(db, recruiter_user, candidate_and_job):
    candidate, job = candidate_and_job
    interview = Interview.objects.create(
        candidate=candidate,
        job=job,
        created_by=recruiter_user,
        status=Interview.STATUS_IN_PROGRESS,
        bot_status="in_call",
        meetstream_bot_id="bot_test_12345",
        meetstream_webhook_token="sec_token_test_xyz",
    )
    InterviewQuestion.objects.create(
        interview=interview,
        sequence_number=1,
        competency="Python Internals",
        question_text="Explain Python GIL and memory management.",
    )
    return interview

@pytest.mark.django_db
class TestMeetStreamLifecycleAndClassifier:

    def test_classifier_premature_departure_during_q1(self, test_interview):
        # Add introductory utterance from AI
        TranscriptEntry.objects.create(
            interview=test_interview,
            sequence_number=1,
            speaker=TranscriptEntry.SPEAKER_AI,
            text="Hello Jane, welcome to the interview. Let us discuss Python GIL.",
            timestamp=timezone.now(),
        )
        # Candidate says 10 words
        TranscriptEntry.objects.create(
            interview=test_interview,
            sequence_number=2,
            speaker=TranscriptEntry.SPEAKER_CANDIDATE,
            text="Yes, I am ready. I know about Python.",
            timestamp=timezone.now(),
        )

        classification = InterviewCompletionClassifier.classify_interview_state(test_interview)
        assert classification["is_completed"] is False
        assert "closing" in classification["reason"].lower() or "insufficient" in classification["reason"].lower()

        # Reconcile terminal status
        int_status, eval_status = InterviewCompletionClassifier.reconcile_terminal_status(
            interview=test_interview,
            bot_status="done"
        )
        test_interview.refresh_from_db()
        assert test_interview.status == Interview.STATUS_FAILED
        assert test_interview.bot_status == "done"
        assert test_interview.plan_data.get("premature_termination") is True

        # Check EvaluationResult created without Nemotron
        eval_res = EvaluationResult.objects.get(interview=test_interview)
        assert eval_res.evaluation_status == EvaluationResult.EVAL_STATUS_INSUFFICIENT
        assert eval_res.overall_score is None
        assert eval_res.competency_scores == {}
        assert "INSUFFICIENT INTERVIEW DATA" in eval_res.evidence_summary

    def test_classifier_successful_completion(self, test_interview):
        # AI Question 1
        TranscriptEntry.objects.create(
            interview=test_interview,
            sequence_number=1,
            speaker=TranscriptEntry.SPEAKER_AI,
            text="Explain Python GIL and memory management.",
            timestamp=timezone.now(),
        )
        # Candidate detailed answer (>100 words)
        detailed_answer = " ".join(["The Global Interpreter Lock prevents multiple native threads from executing Python bytecodes simultaneously."] * 12)
        TranscriptEntry.objects.create(
            interview=test_interview,
            sequence_number=2,
            speaker=TranscriptEntry.SPEAKER_CANDIDATE,
            text=detailed_answer,
            timestamp=timezone.now(),
        )
        # AI Closing Statement
        TranscriptEntry.objects.create(
            interview=test_interview,
            sequence_number=3,
            speaker=TranscriptEntry.SPEAKER_AI,
            text="Thank you very much for your time today Jane. That concludes our technical interview. Have a wonderful rest of your day!",
            timestamp=timezone.now(),
        )

        classification = InterviewCompletionClassifier.classify_interview_state(test_interview)
        assert classification["is_completed"] is True
        assert classification["has_closing"] is True

        with patch("evaluations.tasks.generate_evaluation_task.delay") as mock_eval_task:
            int_status, eval_status = InterviewCompletionClassifier.reconcile_terminal_status(
                interview=test_interview,
                bot_status="done"
            )
            assert int_status == Interview.STATUS_COMPLETED
            mock_eval_task.assert_called_once_with(str(test_interview.id))

    def test_lifecycle_webhook_delivery_and_idempotency(self, test_interview):
        client = APIClient()
        url = f"/api/v1/interviews/meetstream/events/{test_interview.id}/{test_interview.meetstream_webhook_token}/"

        payload = {
            "event": "bot.status_changed",
            "bot_id": test_interview.meetstream_bot_id,
            "status_code": "done",
            "event_id": "evt_unique_101",
            "timestamp": timezone.now().isoformat()
        }

        # 1. First delivery
        resp1 = client.post(url, payload, format="json")
        assert resp1.status_code == 200
        assert resp1.data["status"] == "processed"

        # Check event persisted
        assert InterviewEvent.objects.filter(interview=test_interview, idempotency_key="evt_unique_101").count() == 1

        # 2. Duplicate delivery with same event_id
        resp2 = client.post(url, payload, format="json")
        assert resp2.status_code == 200
        assert resp2.data["status"] == "duplicate_ignored"

        # Ensure no duplicate event records
        assert InterviewEvent.objects.filter(interview=test_interview, idempotency_key="evt_unique_101").count() == 1

    def test_lifecycle_webhook_bot_failure_to_join(self, test_interview):
        client = APIClient()
        url = f"/api/v1/interviews/meetstream/events/{test_interview.id}/{test_interview.meetstream_webhook_token}/"

        payload = {
            "event": "bot.failed",
            "bot_id": test_interview.meetstream_bot_id,
            "status_code": "fatal",
            "event_id": "evt_fatal_202",
            "message": "Could not join Google Meet meeting: link invalid or access denied."
        }

        resp = client.post(url, payload, format="json")
        assert resp.status_code == 200

        test_interview.refresh_from_db()
        assert test_interview.status == Interview.STATUS_FAILED
        assert test_interview.bot_status == "failed"

    def test_periodic_reconciliation_when_webhook_missing(self, test_interview):
        # Simulate active bot in Django that actually finished on MeetStream side
        test_interview.bot_status = "in_call"
        test_interview.save(update_fields=["bot_status"])

        with patch("integrations.meetstream.client.MeetStreamClient.get_bot_status") as mock_get_status:
            mock_get_status.return_value = {
                "bot_id": test_interview.meetstream_bot_id,
                "status": "done"
            }
            reconcile_active_meetstream_bots()

        test_interview.refresh_from_db()
        assert test_interview.bot_status == "done"
        assert test_interview.status == Interview.STATUS_FAILED  # (insufficient transcripts -> failed)

    def test_websocket_disconnect_does_not_mark_interview_completed(self, test_interview):
        from interviews.consumers import MeetStreamBridgeManager
        # Simulate WebSocket registration and disconnect
        mock_bridge = MagicMock()
        MeetStreamBridgeManager.register(str(test_interview.id), test_interview.meetstream_bot_id, mock_bridge)
        assert MeetStreamBridgeManager.get_bridge(str(test_interview.id)) is not None

        # Unregister (disconnect)
        MeetStreamBridgeManager.unregister(str(test_interview.id), test_interview.meetstream_bot_id)
        assert MeetStreamBridgeManager.get_bridge(str(test_interview.id)) is None

        # Verify interview status is completely unaffected by WebSocket disconnect
        test_interview.refresh_from_db()
        assert test_interview.status == Interview.STATUS_IN_PROGRESS
        assert test_interview.bot_status == "in_call"

    def test_lifecycle_bot_stopped_and_kicked_ignore_numeric_status_code_200(self, test_interview):
        client = APIClient()
        url = f"/api/v1/interviews/meetstream/events/{test_interview.id}/{test_interview.meetstream_webhook_token}/"

        # Add minimal transcript so we also confirm transcripts are preserved
        TranscriptEntry.objects.create(
            interview=test_interview,
            sequence_number=1,
            speaker=TranscriptEntry.SPEAKER_CANDIDATE,
            text="Short initial answer.",
            timestamp=timezone.now(),
        )

        # 1. bot.stopped + bot_status=Stopped + status_code=200 (must NOT resolve to '200')
        resp = client.post(
            url,
            {
                "bot_id": test_interview.meetstream_bot_id,
                "event": "bot.stopped",
                "bot_status": "Stopped",
                "status_code": 200,
                "event_id": "evt_stopped_200",
            },
            format="json",
        )
        assert resp.status_code == 200
        test_interview.refresh_from_db()
        assert test_interview.bot_status == "done"
        assert test_interview.status == Interview.STATUS_FAILED
        assert test_interview.transcripts.count() == 1

        # 2. Separate scheduled interview: bot.kicked + status_code=200
        test_interview.status = Interview.STATUS_IN_PROGRESS
        test_interview.bot_status = "in_call"
        test_interview.save(update_fields=["status", "bot_status"])
        resp_kick = client.post(
            url,
            {
                "bot_id": test_interview.meetstream_bot_id,
                "event": "bot.stopped",
                "bot_event": "bot.kicked",
                "bot_status": "Stopped",
                "status_code": 200,
                "event_id": "evt_kicked_200",
            },
            format="json",
        )
        assert resp_kick.status_code == 200
        test_interview.refresh_from_db()
        assert test_interview.bot_status == "failed"
        assert test_interview.status == Interview.STATUS_FAILED

    def test_lifecycle_inmeeting_waitinginlobby_notallowed_ended_error(self, test_interview):
        client = APIClient()
        url = f"/api/v1/interviews/meetstream/events/{test_interview.id}/{test_interview.meetstream_webhook_token}/"

        # Reset interview to scheduled/idle
        test_interview.status = Interview.STATUS_SCHEDULED
        test_interview.bot_status = "idle"
        test_interview.started_at = None
        test_interview.save(update_fields=["status", "bot_status", "started_at"])

        # 1. WaitingInLobby -> calling, keeps interview scheduled
        r_lobby = client.post(
            url,
            {"bot_id": test_interview.meetstream_bot_id, "bot_status": "WaitingInLobby", "status_code": 200, "event_id": "e_lobby"},
            format="json",
        )
        assert r_lobby.status_code == 200
        test_interview.refresh_from_db()
        assert test_interview.bot_status == "calling"
        assert test_interview.status == Interview.STATUS_SCHEDULED

        # 2. InMeeting -> in_call + in_progress
        r_meet = client.post(
            url,
            {"bot_id": test_interview.meetstream_bot_id, "bot_status": "InMeeting", "status_code": 200, "event_id": "e_inmeet"},
            format="json",
        )
        assert r_meet.status_code == 200
        test_interview.refresh_from_db()
        assert test_interview.bot_status == "in_call"
        assert test_interview.status == Interview.STATUS_IN_PROGRESS
        assert test_interview.started_at is not None

        # 3. Ended -> done + reconciled
        r_ended = client.post(
            url,
            {"bot_id": test_interview.meetstream_bot_id, "bot_status": "Ended", "status_code": 200, "event_id": "e_ended"},
            format="json",
        )
        assert r_ended.status_code == 200
        test_interview.refresh_from_db()
        assert test_interview.bot_status == "done"
        assert test_interview.status == Interview.STATUS_FAILED

        # 4. Reset & test notallowed + Error
        for idx, state_val in enumerate(("notallowed", "Error"), start=1):
            test_interview.status = Interview.STATUS_IN_PROGRESS
            test_interview.bot_status = "in_call"
            test_interview.save(update_fields=["status", "bot_status"])
            r_err = client.post(
                url,
                {"bot_id": test_interview.meetstream_bot_id, "bot_status": state_val, "status_code": 500, "event_id": f"e_err_{idx}"},
                format="json",
            )
            assert r_err.status_code == 200
            test_interview.refresh_from_db()
            assert test_interview.bot_status == "failed"
            assert test_interview.status == Interview.STATUS_FAILED

    def test_lifecycle_missing_unknown_mismatch_and_auth_tokens(self, test_interview):
        client = APIClient()
        url = f"/api/v1/interviews/meetstream/events/{test_interview.id}/{test_interview.meetstream_webhook_token}/"

        # 1. Missing lifecycle state (only numeric status_code=200) -> 400, state untouched
        r_missing = client.post(url, {"bot_id": test_interview.meetstream_bot_id, "status_code": 200}, format="json")
        assert r_missing.status_code == 400
        test_interview.refresh_from_db()
        assert test_interview.bot_status == "in_call"
        assert test_interview.status == Interview.STATUS_IN_PROGRESS

        # 2. Unknown lifecycle state -> 200 ignored, state untouched
        r_unknown = client.post(
            url,
            {"bot_id": test_interview.meetstream_bot_id, "bot_status": "UndocumentedAlienState", "event_id": "e_unk"},
            format="json",
        )
        assert r_unknown.status_code == 200
        assert r_unknown.data["status"] == "ignored"
        test_interview.refresh_from_db()
        assert test_interview.bot_status == "in_call"
        assert test_interview.status == Interview.STATUS_IN_PROGRESS

        # 3. Mismatched bot_id -> 400, state untouched
        r_mismatch = client.post(
            url,
            {"bot_id": "wrong_bot_999", "bot_status": "Stopped", "event_id": "e_mismatch"},
            format="json",
        )
        assert r_mismatch.status_code == 400
        test_interview.refresh_from_db()
        assert test_interview.bot_status == "in_call"
        assert test_interview.status == Interview.STATUS_IN_PROGRESS

        # 4. Token authentication edge cases (wrong + malformed non-ASCII)
        for bad_tok in ("wrong_token", "malformed_ünîcødê"):
            bad_url = f"/api/v1/interviews/meetstream/events/{test_interview.id}/{bad_tok}/"
            r_auth = client.post(bad_url, {"bot_id": test_interview.meetstream_bot_id, "bot_status": "Stopped"}, format="json")
            assert r_auth.status_code == 401

    def test_reconcile_uses_shared_normalization_for_bot_status_and_200_codes(self, test_interview):
        test_interview.bot_status = "in_call"
        test_interview.save(update_fields=["bot_status"])

        for remote_payload, expected_bot_status in (
            ({"bot_id": test_interview.meetstream_bot_id, "bot_status": "Stopped", "status_code": 200}, "done"),
            ({"bot_id": test_interview.meetstream_bot_id, "bot_status": "Ended", "status_code": 200}, "done"),
            ({"bot_id": test_interview.meetstream_bot_id, "status": "notallowed", "status_code": 500}, "failed"),
            ({"bot_id": test_interview.meetstream_bot_id, "bot_status": "Error", "status_code": 500}, "failed"),
        ):
            test_interview.status = Interview.STATUS_IN_PROGRESS
            test_interview.bot_status = "in_call"
            test_interview.save(update_fields=["status", "bot_status"])
            with patch("integrations.meetstream.client.MeetStreamClient.get_bot_status", return_value=remote_payload):
                reconcile_active_meetstream_bots()
            test_interview.refresh_from_db()
            assert test_interview.bot_status == expected_bot_status
            assert test_interview.status == Interview.STATUS_FAILED

    def test_inmeeting_triggers_greeting_when_redis_bridge_active_even_without_inmemory_bridge(self, test_interview):
        import json
        import time
        from interviews.consumers import MeetStreamBridgeManager

        MeetStreamBridgeManager.clear_all()
        test_interview.status = Interview.STATUS_SCHEDULED
        test_interview.bot_status = "calling"
        test_interview.started_at = None
        test_interview.save(update_fields=["status", "bot_status", "started_at"])

        # WebSocket transport readiness was already confirmed prior to InMeeting admission
        InterviewEvent.objects.create(
            interview=test_interview,
            event_type="meetstream_ws_transport_ready",
            idempotency_key=f"ws_transport_ready_{test_interview.id}",
            processing_status=InterviewEvent.STATUS_PROCESSED,
            payload={"handshake_type": "ready", "bot_id": test_interview.meetstream_bot_id},
        )

        client = APIClient()
        url = f"/api/v1/interviews/meetstream/events/{test_interview.id}/{test_interview.meetstream_webhook_token}/"

        mock_layer = MagicMock()
        del mock_layer.groups
        mock_layer._group_key.return_value = f"asgi:group:meetstream_bridge_{test_interview.id}".encode("utf8")
        mock_layer.group_expiry = 86400
        mock_redis = MagicMock()
        mock_redis.zcount.return_value = 1
        mock_redis.zscore.return_value = time.time()
        mock_redis.get.return_value = (
            "conn_mock_1|"
            + json.dumps({
                "interview_id": str(test_interview.id),
                "connection_id": "conn_mock_1",
                "channel_name": "specific.mock!chan1",
            })
        ).encode("utf-8")

        with patch("channels.layers.get_channel_layer", return_value=mock_layer), \
             patch("redis.Redis.from_url", return_value=mock_redis), \
             patch("interviews.webhook_views.trigger_initial_ai_greeting.delay") as mock_greeting_delay:
            resp = client.post(
                url,
                {
                    "bot_id": test_interview.meetstream_bot_id,
                    "bot_status": "InMeeting",
                    "status_code": 200,
                    "event_id": "evt_inmeet_redis_active",
                },
                format="json",
            )

        assert resp.status_code == 200
        assert resp.data["greeting_triggered"] is True
        mock_greeting_delay.assert_called_once_with(str(test_interview.id))
        mock_redis.zcount.assert_called_once()
        mock_redis.close.assert_called_once()

    def test_inmeeting_does_not_trigger_greeting_without_active_redis_bridge(self, test_interview):
        from interviews.consumers import MeetStreamBridgeManager

        # Even if in-memory bridge registry has an entry, absent Redis presence/group must NOT trigger
        MeetStreamBridgeManager.clear_all()
        MeetStreamBridgeManager.register(str(test_interview.id), test_interview.meetstream_bot_id, MagicMock())
        test_interview.status = Interview.STATUS_SCHEDULED
        test_interview.bot_status = "calling"
        test_interview.save(update_fields=["status", "bot_status"])

        InterviewEvent.objects.create(
            interview=test_interview,
            event_type="meetstream_ws_transport_ready",
            idempotency_key=f"ws_transport_ready_{test_interview.id}",
            processing_status=InterviewEvent.STATUS_PROCESSED,
            payload={"handshake_type": "ready", "bot_id": test_interview.meetstream_bot_id},
        )

        client = APIClient()
        url = f"/api/v1/interviews/meetstream/events/{test_interview.id}/{test_interview.meetstream_webhook_token}/"

        mock_layer = MagicMock()
        del mock_layer.groups
        mock_layer._group_key.return_value = f"asgi:group:meetstream_bridge_{test_interview.id}".encode("utf8")
        mock_layer.group_expiry = 86400
        mock_redis = MagicMock()
        mock_redis.zcount.return_value = 0
        mock_redis.zcard.return_value = 0
        mock_redis.get.return_value = None

        with patch("channels.layers.get_channel_layer", return_value=mock_layer), \
             patch("redis.Redis.from_url", return_value=mock_redis), \
             patch("interviews.webhook_views.trigger_initial_ai_greeting.delay") as mock_greeting_delay:
            resp = client.post(
                url,
                {
                    "bot_id": test_interview.meetstream_bot_id,
                    "bot_status": "InMeeting",
                    "status_code": 200,
                    "event_id": "evt_inmeet_no_redis",
                },
                format="json",
            )

        assert resp.status_code == 200
        assert resp.data["greeting_triggered"] is False
        mock_greeting_delay.assert_not_called()
        MeetStreamBridgeManager.clear_all()

    def test_duplicate_inmeeting_or_already_processed_greeting_does_not_retrigger(self, test_interview):
        test_interview.status = Interview.STATUS_SCHEDULED
        test_interview.bot_status = "calling"
        test_interview.save(update_fields=["status", "bot_status"])

        # Simulate greeting already processed/delivered
        InterviewEvent.objects.create(
            interview=test_interview,
            event_type="initial_ai_greeting",
            idempotency_key=f"initial_greeting_{test_interview.id}",
            processing_status=InterviewEvent.STATUS_PROCESSED,
            payload={"audio_delivered": True},
        )

        client = APIClient()
        url = f"/api/v1/interviews/meetstream/events/{test_interview.id}/{test_interview.meetstream_webhook_token}/"

        mock_layer = MagicMock()
        mock_layer._group_key.return_value = b"asgi:group:meetstream_bridge_x"
        mock_redis = MagicMock()
        mock_redis.zcount.return_value = 1

        with patch("channels.layers.get_channel_layer", return_value=mock_layer), \
             patch("redis.Redis.from_url", return_value=mock_redis), \
             patch("interviews.webhook_views.trigger_initial_ai_greeting.delay") as mock_greeting_delay:
            r1 = client.post(
                url,
                {"bot_id": test_interview.meetstream_bot_id, "bot_status": "InMeeting", "event_id": "evt_dup_1"},
                format="json",
            )
            r2 = client.post(
                url,
                {"bot_id": test_interview.meetstream_bot_id, "bot_status": "InMeeting", "event_id": "evt_dup_1"},
                format="json",
            )

        assert r1.status_code == 200
        assert r1.data["greeting_triggered"] is False
        assert r2.status_code == 200
        assert r2.data["status"] == "duplicate_ignored"
        mock_greeting_delay.assert_not_called()
