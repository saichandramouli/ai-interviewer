import uuid
import json
import struct
from unittest.mock import patch, MagicMock
from django.test import TestCase
from django.utils import timezone
from channels.testing import WebsocketCommunicator
from accounts.models import User
from candidates.models import Candidate
from jobs.models import Job
from interviews.models import Interview, InterviewQuestion, TranscriptEntry, InterviewEvent
from interviews.services.meetstream_service import TranscriptProcessingService
from interviews.tasks import trigger_initial_ai_greeting
from interviews.consumers import MeetStreamControlConsumer


class InitialAIGreetingTests(TestCase):
    """
    Test suite for automatic Initial AI Greeting / Turn #1 trigger:
    - Idempotency & duplicate event prevention
    - Lock acquisition & release across success/failure
    - Nemotron fallback / greeting formulation
    - TTS synthesis & audio delivery acceptance handling
    - Interruption safety
    - WebSocket consumer ready handshake trigger
    """

    def setUp(self):
        self.user = User.objects.create(email=f"admin_{uuid.uuid4().hex[:6]}@example.com", is_active=True)
        self.candidate = Candidate.objects.create(
            created_by=self.user,
            email=f"candidate_{uuid.uuid4().hex[:6]}@example.com",
            full_name="Jane Doe",
        )
        self.job = Job.objects.create(
            created_by=self.user,
            title="Senior Python Engineer",
            description="Build scalable backend systems",
        )
        self.interview = Interview.objects.create(
            created_by=self.user,
            candidate=self.candidate,
            job=self.job,
            status=Interview.STATUS_SCHEDULED,
            meeting_url="https://meet.google.com/test-greeting",
            meetstream_bot_id="bot_test_greeting_001",
            meetstream_webhook_token="tok_test_greeting_123",
            plan_data={
                "bot_name": "AI Technical Interviewer",
                "introduction": "Welcome to your interview Jane. Let us get started with system design.",
            },
        )
        self.question = InterviewQuestion.objects.create(
            interview=self.interview,
            sequence_number=1,
            question_text="Describe how you design a high-throughput message queue.",
        )

        # Generate 250ms of dummy PCM16LE audio bytes (12,000 samples @ 48kHz = 24,000 bytes)
        samples = [0] * 12000
        self.dummy_audio_bytes = struct.pack(f"<{len(samples)}h", *samples)

    @patch("interviews.services.meetstream_service.TranscriptProcessingService.stream_tts_audio_to_meet")
    @patch("integrations.speech.factory.SpeechProviderFactory.get_tts_provider")
    def test_successful_initial_greeting_delivery(self, mock_get_tts, mock_stream_audio):
        """
        Verifies turn #1 greeting delivery:
        - Greeting generated and synthesized
        - Audio delivered via stream_tts_audio_to_meet
        - AI TranscriptEntry recorded
        - Interview status transitions to in_progress
        - InterviewEvent marked processed
        - is_ai_speaking released
        """
        mock_tts_provider = MagicMock()
        mock_tts_result = MagicMock()
        mock_tts_result.audio_bytes = self.dummy_audio_bytes
        mock_tts_provider.synthesize.return_value = mock_tts_result
        mock_get_tts.return_value = mock_tts_provider

        mock_stream_audio.return_value = True

        res = TranscriptProcessingService.deliver_initial_ai_greeting(str(self.interview.id))

        self.assertEqual(res["status"], "delivered")
        self.assertTrue(res["audio_delivered"])
        self.assertIn("Welcome to your interview Jane", res["greeting_text"])

        # Check DB states
        self.interview.refresh_from_db()
        self.assertEqual(self.interview.status, Interview.STATUS_IN_PROGRESS)
        self.assertFalse(self.interview.is_ai_speaking)
        self.assertIsNotNone(self.interview.started_at)

        # Check transcript entry
        ai_entry = TranscriptEntry.objects.filter(interview=self.interview, speaker=TranscriptEntry.SPEAKER_AI).first()
        self.assertIsNotNone(ai_entry)
        self.assertEqual(ai_entry.turn_order, 1)
        self.assertEqual(ai_entry.sequence_number, 1)
        self.assertEqual(ai_entry.text, self.interview.plan_data["introduction"])

        # Check InterviewEvent idempotency record
        event = InterviewEvent.objects.get(
            interview=self.interview,
            idempotency_key=f"initial_greeting_{self.interview.id}"
        )
        self.assertEqual(event.processing_status, InterviewEvent.STATUS_PROCESSED)
        self.assertTrue(event.payload["audio_delivered"])

    @patch("interviews.services.meetstream_service.TranscriptProcessingService.stream_tts_audio_to_meet")
    @patch("integrations.speech.factory.SpeechProviderFactory.get_tts_provider")
    def test_idempotency_duplicate_trigger_prevented(self, mock_get_tts, mock_stream_audio):
        """
        Verifies that duplicate execution of greeting (e.g. duplicate ready frames,
        reconnects, or duplicate Celery tasks) runs only once.
        """
        mock_tts_provider = MagicMock()
        mock_tts_result = MagicMock()
        mock_tts_result.audio_bytes = self.dummy_audio_bytes
        mock_tts_provider.synthesize.return_value = mock_tts_result
        mock_get_tts.return_value = mock_tts_provider
        mock_stream_audio.return_value = True

        # First run
        res1 = TranscriptProcessingService.deliver_initial_ai_greeting(str(self.interview.id))
        self.assertEqual(res1["status"], "delivered")

        # Second run (simulating duplicate ready event or reconnected bot)
        res2 = TranscriptProcessingService.deliver_initial_ai_greeting(str(self.interview.id))
        self.assertEqual(res2["status"], "skipped")
        self.assertEqual(res2["reason"], "already_claimed")

        # Third run through Celery task wrapper
        res3 = trigger_initial_ai_greeting(str(self.interview.id))
        self.assertEqual(res3["status"], "skipped")

        # Verify only 1 transcript entry exists
        ai_entries = TranscriptEntry.objects.filter(interview=self.interview, speaker=TranscriptEntry.SPEAKER_AI)
        self.assertEqual(ai_entries.count(), 1)

    @patch("interviews.services.meetstream_service.TranscriptProcessingService.stream_tts_audio_to_meet")
    @patch("integrations.speech.factory.SpeechProviderFactory.get_tts_provider")
    def test_audio_delivery_failure_distinguished_safely(self, mock_get_tts, mock_stream_audio):
        """
        Verifies that if audio delivery is not accepted/fails (e.g. WebSocket not yet ready),
        the system distinguishes audio_delivered=False while preserving transcript and releasing turn lock.
        """
        mock_tts_provider = MagicMock()
        mock_tts_result = MagicMock()
        mock_tts_result.audio_bytes = self.dummy_audio_bytes
        mock_tts_provider.synthesize.return_value = mock_tts_result
        mock_get_tts.return_value = mock_tts_provider

        # Audio stream returns False (delivery unaccepted / bridge missing)
        mock_stream_audio.return_value = False

        res = TranscriptProcessingService.deliver_initial_ai_greeting(str(self.interview.id))
        self.assertEqual(res["status"], "delivered")
        self.assertFalse(res["audio_delivered"])

        self.interview.refresh_from_db()
        self.assertFalse(self.interview.is_ai_speaking)

        event = InterviewEvent.objects.get(
            interview=self.interview,
            idempotency_key=f"initial_greeting_{self.interview.id}"
        )
        self.assertFalse(event.payload["audio_delivered"])

    @patch("integrations.speech.factory.SpeechProviderFactory.get_tts_provider")
    def test_tts_failure_clears_turn_lock_and_marks_failed(self, mock_get_tts):
        """
        Verifies that if TTS fails, is_ai_speaking is reset to False and
        InterviewEvent is marked as failed.
        """
        mock_tts_provider = MagicMock()
        mock_tts_provider.synthesize.side_effect = RuntimeError("TTS Service unavailable")
        mock_get_tts.return_value = mock_tts_provider

        with self.assertRaises(RuntimeError):
            TranscriptProcessingService.deliver_initial_ai_greeting(str(self.interview.id))

        self.interview.refresh_from_db()
        self.assertFalse(self.interview.is_ai_speaking)

        event = InterviewEvent.objects.get(
            interview=self.interview,
            idempotency_key=f"initial_greeting_{self.interview.id}"
        )
        self.assertEqual(event.processing_status, InterviewEvent.STATUS_FAILED)
        self.assertIn("TTS Service unavailable", event.error_message)

    @patch("interviews.services.meetstream_service.TranscriptProcessingService.stream_tts_audio_to_meet")
    @patch("integrations.speech.factory.SpeechProviderFactory.get_tts_provider")
    def test_candidate_preexisting_turn_does_not_overlap(self, mock_get_tts, mock_stream_audio):
        """
        Verifies that if a candidate turn or AI transcript already exists prior to greeting,
        deliver_initial_ai_greeting exits cleanly without overwriting or duplicate turn creation.
        """
        TranscriptEntry.objects.create(
            interview=self.interview,
            sequence_number=1,
            speaker=TranscriptEntry.SPEAKER_AI,
            text="Existing prior AI message",
            timestamp=timezone.now(),
        )

        res = TranscriptProcessingService.deliver_initial_ai_greeting(str(self.interview.id))
        self.assertEqual(res["status"], "skipped")
        self.assertEqual(res["reason"], "already_spoken")

    @patch("interviews.tasks.trigger_initial_ai_greeting.delay")
    def test_consumer_receive_ready_triggers_greeting_task(self, mock_task_delay):
        """
        Verifies unit-level invocation of _trigger_greeting_task when a bot ready handshake arrives.
        """
        consumer = MeetStreamControlConsumer()
        consumer.interview_id = str(self.interview.id)
        consumer.bot_id = self.interview.meetstream_bot_id
        consumer._trigger_greeting_task(str(self.interview.id))

        mock_task_delay.assert_called_once_with(str(self.interview.id))

    @patch("interviews.services.meetstream_service.TranscriptProcessingService.stream_tts_audio_to_meet")
    @patch("integrations.speech.factory.SpeechProviderFactory.get_tts_provider")
    def test_failed_audio_delivery_distinguishes_generated_vs_delivered_and_allows_safe_retry(
        self, mock_get_tts, mock_stream_audio
    ):
        """
        If WebSocket disconnects during greeting generation (audio_delivered=False):
        - InterviewEvent(initial_greeting_<id>) stays STATUS_FAILED (not PROCESSED)
        - Generated transcript is preserved cleanly
        - is_ai_speaking is cleared back to False
        - Reconnect retry succeeds cleanly without duplicating the AI transcript
        - Subsequent duplicate calls after success are skipped via already_claimed
        """
        mock_tts_provider = MagicMock()
        mock_tts_result = MagicMock()
        mock_tts_result.audio_bytes = self.dummy_audio_bytes
        mock_tts_provider.synthesize.return_value = mock_tts_result
        mock_get_tts.return_value = mock_tts_provider

        # 1. Disconnect during generation -> stream returns False
        mock_stream_audio.return_value = False
        res1 = TranscriptProcessingService.deliver_initial_ai_greeting(str(self.interview.id))
        self.assertEqual(res1["status"], "delivered")
        self.assertTrue(res1["audio_generated"])
        self.assertFalse(res1["audio_delivered"])
        self.assertTrue(res1["retryable"])

        self.interview.refresh_from_db()
        self.assertFalse(self.interview.is_ai_speaking)

        evt = InterviewEvent.objects.get(
            interview=self.interview,
            idempotency_key=f"initial_greeting_{self.interview.id}",
        )
        self.assertEqual(evt.processing_status, InterviewEvent.STATUS_FAILED)
        self.assertTrue(evt.payload["audio_generated"])
        self.assertFalse(evt.payload["audio_delivered"])
        self.assertEqual(TranscriptEntry.objects.filter(interview=self.interview, speaker=TranscriptEntry.SPEAKER_AI).count(), 1)

        # 2. Reconnect succeeds -> retries audio delivery and reuses preserved transcript
        mock_stream_audio.return_value = True
        res2 = TranscriptProcessingService.deliver_initial_ai_greeting(str(self.interview.id))
        self.assertEqual(res2["status"], "delivered")
        self.assertTrue(res2["audio_generated"])
        self.assertTrue(res2["audio_delivered"])
        self.assertFalse(res2["retryable"])
        self.assertEqual(res2["transcript_id"], res1["transcript_id"])
        self.assertEqual(TranscriptEntry.objects.filter(interview=self.interview, speaker=TranscriptEntry.SPEAKER_AI).count(), 1)

        evt.refresh_from_db()
        self.assertEqual(evt.processing_status, InterviewEvent.STATUS_PROCESSED)
        self.assertTrue(evt.payload["audio_delivered"])

        # 3. Duplicate ready/InMeeting attempt after success skips safely
        res3 = TranscriptProcessingService.deliver_initial_ai_greeting(str(self.interview.id))
        self.assertEqual(res3["status"], "skipped")
        self.assertEqual(res3["reason"], "already_claimed")
        self.assertEqual(mock_stream_audio.call_count, 2)
