import pytest
import uuid
import threading
import typing
from unittest.mock import patch, MagicMock
from django.db import connections
from django.test import override_settings
from django.urls import resolve, Resolver404
from django.utils import timezone
from rest_framework.test import APIClient
from rest_framework import status

from accounts.models import User
from candidates.models import Candidate
from jobs.models import Job
from interviews.models import Interview, InterviewQuestion, InterviewEvent, TranscriptEntry
from evaluations.models import EvaluationResult
from interviews.services.meetstream_service import TranscriptProcessingService
from interviews.services.dialogue_service import DialogueTurnResponse


@pytest.fixture
def recruiter_user(db):
    return User.objects.create_user(
        email="recruiter_test@people-prime.com",
        password="TestPassword123!",
        is_active=True,
    )


@pytest.fixture
def candidate_obj(db, recruiter_user):
    return Candidate.objects.create(
        created_by=recruiter_user,
        full_name="Jane Doe",
        email="jane.doe@example.com",
        phone_number="+1234567890",
    )


@pytest.fixture
def job_obj(db, recruiter_user):
    return Job.objects.create(
        created_by=recruiter_user,
        title="Full Stack Software Engineer",
        description="Build Python and React applications.",
    )


@pytest.fixture
def interview_obj(db, recruiter_user, candidate_obj, job_obj):
    return Interview.objects.create(
        created_by=recruiter_user,
        candidate=candidate_obj,
        job=job_obj,
        status=Interview.STATUS_IN_PROGRESS,
        meeting_url="https://meet.google.com/abc-defg-hij",
        meetstream_bot_id="bot_12345_test",
        meetstream_webhook_token="sec_token_9876543210_valid",
        plan_data={"bot_name": "People-Prime AI Interviewer"},
    )


@pytest.mark.django_db
class TestMeetStreamLiveTranscription:

    def test_valid_transcript_webhook(self, client, interview_obj):
        url = f"/api/v1/interviews/meetstream/transcript/{interview_obj.id}/{interview_obj.meetstream_webhook_token}/"
        payload = {
            "bot_id": "bot_12345_test",
            "speakerName": "Jane Doe",
            "speakerId": "candidate_1",
            "transcript": "I have four years of experience building Django REST APIs and React frontends.",
            "timestamp": timezone.now().isoformat(),
            "is_final": True,
            "end_of_turn": False,
        }

        response = client.post(url, data=payload, content_type="application/json")
        assert response.status_code == status.HTTP_200_OK
        assert response.data["status"] == "accepted"

        # Check transcript saved in database
        entry = TranscriptEntry.objects.get(id=response.data["entry_id"])
        assert entry.interview == interview_obj
        assert entry.speaker == TranscriptEntry.SPEAKER_CANDIDATE
        assert "Django REST APIs" in entry.text

    def test_invalid_webhook_secret_rejected(self, client, interview_obj):
        url = f"/api/v1/interviews/meetstream/transcript/{interview_obj.id}/wrong_invalid_secret_token/"
        payload = {
            "bot_id": "bot_12345_test",
            "transcript": "Hello interviewer.",
        }
        response = client.post(url, data=payload, content_type="application/json")
        assert response.status_code == status.HTTP_401_UNAUTHORIZED

    def test_unknown_interview_id_returns_404(self, client):
        unknown_id = uuid.uuid4()
        url = f"/api/v1/interviews/meetstream/transcript/{unknown_id}/valid_token/"
        payload = {"bot_id": "bot_123", "transcript": "Hello."}
        response = client.post(url, data=payload, content_type="application/json")
        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_missing_bot_id_returns_400(self, client, interview_obj):
        url = f"/api/v1/interviews/meetstream/transcript/{interview_obj.id}/{interview_obj.meetstream_webhook_token}/"
        payload = {"transcript": "Hello world without bot ID"}
        response = client.post(url, data=payload, content_type="application/json")
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_empty_transcript_ignored_gracefully(self, client, interview_obj):
        url = f"/api/v1/interviews/meetstream/transcript/{interview_obj.id}/{interview_obj.meetstream_webhook_token}/"
        payload = {"bot_id": "bot_12345_test", "transcript": "   "}
        response = client.post(url, data=payload, content_type="application/json")
        assert response.status_code == status.HTTP_200_OK
        assert response.data["status"] == "ignored"

    def test_duplicate_transcript_prevented(self, interview_obj):
        entry1 = TranscriptProcessingService.ingest_transcript_event(
            interview=interview_obj,
            bot_id="bot_12345_test",
            transcript_text="I led the migration from monolithic to microservices.",
            speaker_name="Jane Doe",
        )
        entry2 = TranscriptProcessingService.ingest_transcript_event(
            interview=interview_obj,
            bot_id="bot_12345_test",
            transcript_text="I led the migration from monolithic to microservices.",
            speaker_name="Jane Doe",
        )
        # Should return same instance, preventing duplicate rows
        assert entry1.id == entry2.id
        assert TranscriptEntry.objects.filter(interview=interview_obj).count() == 1

    @patch("interviews.services.meetstream_service.TranscriptProcessingService.stream_tts_audio_to_meet", return_value=True)
    @patch("interviews.services.dialogue_service.NemotronDialogueService.generate_dialogue_turn")
    @patch("integrations.speech.factory.SpeechProviderFactory.get_tts_provider")
    def test_candidate_transcript_triggers_ai_response(self, mock_get_tts, mock_dialogue, mock_stream, interview_obj):
        mock_dialogue.return_value = DialogueTurnResponse(
            message="That sounds great. Can you describe how you managed database transactions across those microservices?",
            response_type="follow_up",
            next_action="continue",
        )
        mock_tts_provider = MagicMock()
        mock_tts_provider.synthesize.return_value = MagicMock(audio_bytes=b"fake_mp3_audio")
        mock_get_tts.return_value = mock_tts_provider

        cand_entry = TranscriptProcessingService.ingest_transcript_event(
            interview=interview_obj,
            bot_id="bot_12345_test",
            transcript_text="I designed the event-driven event sourcing system.",
            speaker_name="Jane Doe",
        )

        ai_entry = TranscriptProcessingService.process_candidate_turn(
            interview_id=str(interview_obj.id),
            transcript_entry_id=cand_entry.id,
        )

        assert ai_entry is not None
        assert ai_entry.speaker == TranscriptEntry.SPEAKER_AI
        assert "microservices" in ai_entry.text
        assert mock_dialogue.called
        assert mock_tts_provider.synthesize.called

        # Verify candidate entry is marked processed
        cand_entry.refresh_from_db()
        assert cand_entry.is_processed is True

    @patch("interviews.services.dialogue_service.NemotronDialogueService.generate_dialogue_turn")
    def test_interviewer_transcript_does_not_trigger_ai_response(self, mock_dialogue, interview_obj):
        ai_echo_entry = TranscriptProcessingService.ingest_transcript_event(
            interview=interview_obj,
            bot_id="bot_12345_test",
            transcript_text="Can you describe your experience with Python?",
            speaker_name="People-Prime AI Interviewer",
        )
        assert ai_echo_entry.speaker == TranscriptEntry.SPEAKER_AI

        result = TranscriptProcessingService.process_candidate_turn(
            interview_id=str(interview_obj.id),
            transcript_entry_id=ai_echo_entry.id,
        )
        assert result is None
        assert not mock_dialogue.called

    @patch("interviews.services.meetstream_service.TranscriptProcessingService.stream_tts_audio_to_meet", return_value=True)
    @patch("interviews.services.dialogue_service.NemotronDialogueService.generate_dialogue_turn")
    @patch("integrations.speech.factory.SpeechProviderFactory.get_tts_provider")
    def test_interview_with_multiple_questions_progression(
        self, mock_get_tts, mock_dialogue, mock_stream, interview_obj, recruiter_user, candidate_obj, job_obj
    ):
        """
        Test A: Interview with multiple InterviewQuestion records progresses cleanly
        without FieldError and ignores events from unrelated interviews.
        """
        q1 = InterviewQuestion.objects.create(
            interview=interview_obj,
            sequence_number=1,
            question_text="Explain how database indexing works.",
        )
        q2 = InterviewQuestion.objects.create(
            interview=interview_obj,
            sequence_number=2,
            question_text="How do you handle distributed locking?",
        )

        # Create an unrelated interview with processed events to confirm strict isolation
        other_interview = Interview.objects.create(
            created_by=recruiter_user,
            candidate=candidate_obj,
            job=job_obj,
            status=Interview.STATUS_IN_PROGRESS,
        )
        InterviewEvent.objects.create(
            interview=other_interview,
            idempotency_key=f"unrelated_{uuid.uuid4().hex[:8]}",
            event_type="live_ai_turn",
            processing_status=InterviewEvent.STATUS_PROCESSED,
            payload={"question_sequence": 1, "next_action": "continue"},
        )

        mock_tts_provider = MagicMock()
        mock_tts_provider.synthesize.return_value = MagicMock(audio_bytes=b"pcm_bytes")
        mock_get_tts.return_value = mock_tts_provider

        mock_dialogue.side_effect = [
            DialogueTurnResponse(
                message="Good point on B-trees. Could you clarify index selectivity?",
                response_type="follow_up",
                next_action="follow_up",
                related_question_id=q1.id,
            ),
            DialogueTurnResponse(
                message="Great explanation. Let us move to distributed locking.",
                response_type="question",
                next_action="continue",
                related_question_id=q1.id,
            ),
            DialogueTurnResponse(
                message="Thank you. Now tell me about Redis vs Postgres locks.",
                response_type="question",
                next_action="continue",
                related_question_id=q2.id,
            ),
        ]

        # Turn 1: selects Q1, Nemotron returns follow_up so Q1 stays active
        cand_1 = TranscriptProcessingService.ingest_transcript_event(
            interview=interview_obj,
            bot_id="bot_12345_test",
            transcript_text="Indexes speed up reads using B-trees.",
            speaker_name="Jane Doe",
        )
        ai_1 = TranscriptProcessingService.process_candidate_turn(str(interview_obj.id), cand_1.id)
        assert ai_1 is not None
        assert mock_dialogue.call_args_list[0].kwargs["current_question"] == q1

        # Turn 2: Q1 remained unretired because Turn 1 was a follow_up; now returns continue
        cand_2 = TranscriptProcessingService.ingest_transcript_event(
            interview=interview_obj,
            bot_id="bot_12345_test",
            transcript_text="High cardinality columns make better selective indexes.",
            speaker_name="Jane Doe",
        )
        ai_2 = TranscriptProcessingService.process_candidate_turn(str(interview_obj.id), cand_2.id)
        assert ai_2 is not None
        assert mock_dialogue.call_args_list[1].kwargs["current_question"] == q1

        # Turn 3: Q1 was retired by Turn 2, so Q2 is now selected
        cand_3 = TranscriptProcessingService.ingest_transcript_event(
            interview=interview_obj,
            bot_id="bot_12345_test",
            transcript_text="We use fencing tokens to ensure mutual exclusion.",
            speaker_name="Jane Doe",
        )
        ai_3 = TranscriptProcessingService.process_candidate_turn(str(interview_obj.id), cand_3.id)
        assert ai_3 is not None
        assert mock_dialogue.call_args_list[2].kwargs["current_question"] == q2

        interview_obj.refresh_from_db()
        assert interview_obj.is_ai_speaking is False
        assert interview_obj.last_turn_processed == 3

    @patch("interviews.services.meetstream_service.TranscriptProcessingService.stream_tts_audio_to_meet", return_value=True)
    @patch("interviews.services.dialogue_service.NemotronDialogueService.generate_dialogue_turn")
    @patch("integrations.speech.factory.SpeechProviderFactory.get_tts_provider")
    def test_interview_without_questions_safe_handling(self, mock_get_tts, mock_dialogue, mock_stream, interview_obj):
        """
        Test B: Interview with zero InterviewQuestion records processes candidate turns
        safely without ORM error.
        """
        assert interview_obj.questions.count() == 0

        mock_tts_provider = MagicMock()
        mock_tts_provider.synthesize.return_value = MagicMock(audio_bytes=b"pcm_bytes")
        mock_get_tts.return_value = mock_tts_provider
        mock_dialogue.return_value = DialogueTurnResponse(
            message="Thanks for sharing your background.",
            response_type="follow_up",
            next_action="continue",
            related_question_id=None,
        )

        cand_entry = TranscriptProcessingService.ingest_transcript_event(
            interview=interview_obj,
            bot_id="bot_12345_test",
            transcript_text="I have worked with Django for five years.",
            speaker_name="Jane Doe",
        )
        ai_entry = TranscriptProcessingService.process_candidate_turn(str(interview_obj.id), cand_entry.id)

        assert ai_entry is not None
        assert mock_dialogue.call_args.kwargs["current_question"] is None
        interview_obj.refresh_from_db()
        assert interview_obj.is_ai_speaking is False

    @patch("interviews.services.dialogue_service.NemotronDialogueService.generate_dialogue_turn")
    @patch("integrations.speech.factory.SpeechProviderFactory.get_tts_provider")
    def test_ai_already_speaking_guard_prevents_overlap(self, mock_get_tts, mock_dialogue, interview_obj):
        """
        Test C: When interview.is_ai_speaking is True, candidate-turn processing exits
        safely without starting Nemotron/TTS generation or altering the speaking state.
        """
        interview_obj.is_ai_speaking = True
        interview_obj.last_turn_processed = 2
        interview_obj.save(update_fields=["is_ai_speaking", "last_turn_processed"])

        cand_entry = TranscriptProcessingService.ingest_transcript_event(
            interview=interview_obj,
            bot_id="bot_12345_test",
            transcript_text="Overlapping candidate speech.",
            speaker_name="Jane Doe",
        )

        result = TranscriptProcessingService.process_candidate_turn(str(interview_obj.id), cand_entry.id)

        assert result is None
        assert not mock_dialogue.called
        assert not mock_get_tts.called

        interview_obj.refresh_from_db()
        assert interview_obj.is_ai_speaking is True
        assert interview_obj.last_turn_processed == 2

        cand_entry.refresh_from_db()
        assert cand_entry.is_processed is False

    def test_typing_annotations_evaluate_cleanly(self):
        """
        Test E (Annotation check): Ensures Dict and Any annotations evaluate cleanly.
        """
        hints = typing.get_type_hints(TranscriptProcessingService.deliver_initial_ai_greeting)
        assert "return" in hints


@pytest.mark.django_db(transaction=True)
class TestMeetStreamCandidateTurnConcurrency:

    def test_concurrent_candidate_turns_prevent_overlapping_ai(self):
        """
        Test D: Two concurrent candidate-turn tasks on the same interview are serialized
        by the DB row lock and is_ai_speaking guard so only one AI turn executes.
        """
        recruiter = User.objects.create_user(
            email=f"conc_recruiter_{uuid.uuid4().hex[:6]}@people-prime.com",
            password="TestPassword123!",
            is_active=True,
        )
        candidate = Candidate.objects.create(
            created_by=recruiter,
            full_name="Concurrent Candidate",
            email=f"conc_cand_{uuid.uuid4().hex[:6]}@example.com",
        )
        job = Job.objects.create(
            created_by=recruiter,
            title="Systems Engineer",
            description="Concurrency testing.",
        )
        interview = Interview.objects.create(
            created_by=recruiter,
            candidate=candidate,
            job=job,
            status=Interview.STATUS_IN_PROGRESS,
            meetstream_bot_id="bot_conc_001",
            meetstream_webhook_token="tok_conc_001",
        )
        q1 = InterviewQuestion.objects.create(
            interview=interview,
            sequence_number=1,
            question_text="Describe thread safety.",
        )

        entry_1 = TranscriptProcessingService.ingest_transcript_event(
            interview=interview,
            bot_id="bot_conc_001",
            transcript_text="First candidate utterance.",
            speaker_name="Concurrent Candidate",
        )
        entry_2 = TranscriptProcessingService.ingest_transcript_event(
            interview=interview,
            bot_id="bot_conc_001",
            transcript_text="Second overlapping candidate utterance.",
            speaker_name="Concurrent Candidate",
        )

        entered_dialogue = threading.Event()
        release_dialogue = threading.Event()
        results = []
        errors = []

        def fake_dialogue(**kwargs):
            entered_dialogue.set()
            release_dialogue.wait(timeout=5.0)
            return DialogueTurnResponse(
                message="Single serialized AI response.",
                response_type="question",
                next_action="continue",
                related_question_id=q1.id,
            )

        mock_tts_provider = MagicMock()
        mock_tts_provider.synthesize.return_value = MagicMock(audio_bytes=b"pcm_bytes")

        with patch("interviews.services.dialogue_service.NemotronDialogueService.generate_dialogue_turn", side_effect=fake_dialogue) as mock_dialogue, \
             patch("integrations.speech.factory.SpeechProviderFactory.get_tts_provider", return_value=mock_tts_provider), \
             patch("interviews.services.meetstream_service.TranscriptProcessingService.stream_tts_audio_to_meet", return_value=True):

            def run_turn(entry_id):
                try:
                    res = TranscriptProcessingService.process_candidate_turn(str(interview.id), entry_id)
                    results.append(res)
                except Exception as exc:
                    errors.append(exc)
                finally:
                    connections.close_all()

            t1 = threading.Thread(target=run_turn, args=(entry_1.id,))
            t1.start()

            # Wait until t1 has acquired is_ai_speaking=True and entered Nemotron call
            assert entered_dialogue.wait(timeout=5.0) is True

            # Launch concurrent t2 while t1 is actively generating AI dialogue
            t2 = threading.Thread(target=run_turn, args=(entry_2.id,))
            t2.start()
            t2.join(timeout=5.0)

            # Release t1 so it completes cleanly
            release_dialogue.set()
            t1.join(timeout=5.0)

        assert errors == []
        assert mock_dialogue.call_count == 1
        assert mock_tts_provider.synthesize.call_count == 1

        ai_entries = TranscriptEntry.objects.filter(interview=interview, speaker=TranscriptEntry.SPEAKER_AI)
        assert ai_entries.count() == 1
        interview.refresh_from_db()
        assert interview.is_ai_speaking is False
        assert interview.last_turn_processed == 1

    def test_concurrent_initial_greeting_attempts_deliver_only_once(self):
        """
        Two concurrent deliver_initial_ai_greeting calls (e.g. simultaneous InMeeting webhook
        and WebSocket ready handshake) are serialized so only one synthesizes and delivers audio.
        """
        recruiter = User.objects.create_user(
            email=f"greet_conc_rec_{uuid.uuid4().hex[:6]}@people-prime.com",
            password="TestPassword123!",
            is_active=True,
        )
        candidate = Candidate.objects.create(
            created_by=recruiter,
            full_name="Concurrent Greeting Candidate",
            email=f"greet_conc_cand_{uuid.uuid4().hex[:6]}@example.com",
        )
        job = Job.objects.create(
            created_by=recruiter,
            title="Platform Engineer",
            description="Concurrency greeting test.",
        )
        interview = Interview.objects.create(
            created_by=recruiter,
            candidate=candidate,
            job=job,
            status=Interview.STATUS_SCHEDULED,
            meetstream_bot_id="bot_greet_conc_001",
            meetstream_webhook_token="tok_greet_conc_001",
            plan_data={"introduction": "Welcome to your Platform Engineer interview."},
        )

        entered_tts = threading.Event()
        release_tts = threading.Event()
        results = []
        errors = []

        class SlowMockTTS:
            def synthesize(self, text, language="en-US"):
                entered_tts.set()
                release_tts.wait(timeout=5.0)
                return MagicMock(audio_bytes=b"pcm_bytes")

        with patch("integrations.speech.factory.SpeechProviderFactory.get_tts_provider", return_value=SlowMockTTS()), \
             patch("interviews.services.meetstream_service.TranscriptProcessingService.stream_tts_audio_to_meet", return_value=True) as mock_stream:

            def run_greeting():
                try:
                    results.append(TranscriptProcessingService.deliver_initial_ai_greeting(str(interview.id)))
                except Exception as exc:
                    errors.append(exc)
                finally:
                    connections.close_all()

            t1 = threading.Thread(target=run_greeting)
            t1.start()
            assert entered_tts.wait(timeout=5.0) is True

            t2 = threading.Thread(target=run_greeting)
            t2.start()
            t2.join(timeout=5.0)

            release_tts.set()
            t1.join(timeout=5.0)

        assert errors == []
        assert mock_stream.call_count == 1
        statuses = sorted(r["status"] for r in results)
        assert statuses == ["delivered", "skipped"]
        assert TranscriptEntry.objects.filter(interview=interview, speaker=TranscriptEntry.SPEAKER_AI).count() == 1


@pytest.mark.django_db
class TestPhase3ASpeakerClassificationAndPhase3DTranscriptHardening:

    def test_speaker_classification_candidate_names_with_ai_and_ambiguous_cases(self, interview_obj):
        # 1. Candidates named Sai and Claire (must NEVER be misclassified due to 'ai' substring)
        for cand_name in ("Sai", "Sai chandra Mouli", "Claire", "SAI", "claire"):
            entry = TranscriptProcessingService.ingest_transcript_event(
                interview=interview_obj,
                bot_id=interview_obj.meetstream_bot_id,
                transcript_text=f"Answer from {cand_name}.",
                speaker_name=cand_name,
                speaker_id=f"cand_{cand_name.lower().replace(' ', '_')}",
            )
            assert entry.speaker == TranscriptEntry.SPEAKER_CANDIDATE, f"Misclassified {cand_name} as AI!"

        # 2. Ambiguous participant literally named 'AI' without bot speaker_id or bot_name match
        ambiguous_entry = TranscriptProcessingService.ingest_transcript_event(
            interview=interview_obj,
            bot_id=interview_obj.meetstream_bot_id,
            transcript_text="Ambiguous speaker display name.",
            speaker_name="AI",
            speaker_id="usr_participant_44",
        )
        assert ambiguous_entry.speaker == TranscriptEntry.SPEAKER_CANDIDATE

        # 3. Missing speaker_id and missing/null speaker_name, plus unrecognized speaker
        for spk_name, spk_id in ((None, None), ("", ""), ("Unknown Guest", "spk_xyz")):
            e = TranscriptProcessingService.ingest_transcript_event(
                interview=interview_obj,
                bot_id=interview_obj.meetstream_bot_id,
                transcript_text=f"Message {spk_name!r}",
                speaker_name=spk_name,
                speaker_id=spk_id,
            )
            assert e.speaker == TranscriptEntry.SPEAKER_CANDIDATE

        # 4. Actual bot speaker identification (by bot_id, ai_bot, and configured bot_name case-insensitively)
        bot_by_id = TranscriptProcessingService.ingest_transcript_event(
            interview=interview_obj,
            bot_id=interview_obj.meetstream_bot_id,
            transcript_text="Bot prompt by id.",
            speaker_name="",
            speaker_id="BOT_12345_TEST",
        )
        assert bot_by_id.speaker == TranscriptEntry.SPEAKER_AI

        bot_by_name = TranscriptProcessingService.ingest_transcript_event(
            interview=interview_obj,
            bot_id=interview_obj.meetstream_bot_id,
            transcript_text="Bot prompt by name.",
            speaker_name="people-prime ai interviewer",
            speaker_id="",
        )
        assert bot_by_name.speaker == TranscriptEntry.SPEAKER_AI

    @override_settings(CELERY_TASK_ALWAYS_EAGER=True)
    @patch("interviews.services.dialogue_service.NemotronDialogueService.generate_dialogue_turn")
    @patch("integrations.speech.factory.SpeechProviderFactory.get_tts_provider")
    def test_candidate_named_sai_webhook_triggers_ai_response(self, mock_get_tts, mock_dialogue, client, interview_obj):
        InterviewQuestion.objects.create(interview=interview_obj, sequence_number=1, question_text="Explain Redis.")
        mock_dialogue.return_value = DialogueTurnResponse(
            message="Great overview Sai. What eviction policy did you use?",
            response_type="follow_up",
            next_action="follow_up",
        )
        mock_tts = MagicMock()
        mock_tts.synthesize.return_value = MagicMock(audio_bytes=b"pcm_bytes")
        mock_get_tts.return_value = mock_tts

        url = f"/api/v1/interviews/meetstream/transcript/{interview_obj.id}/{interview_obj.meetstream_webhook_token}/"
        with patch("interviews.services.meetstream_service.TranscriptProcessingService.stream_tts_audio_to_meet", return_value=True):
            resp = client.post(
                url,
                data={
                    "bot_id": interview_obj.meetstream_bot_id,
                    "speakerName": "Sai chandra Mouli",
                    "speakerId": "meet_user_1",
                    "transcript": "We configured Redis with LRU caching and sentinel failover.",
                    "end_of_turn": True,
                },
                content_type="application/json",
            )
        assert resp.status_code == 200
        assert mock_dialogue.call_count == 1
        assert TranscriptEntry.objects.filter(interview=interview_obj, speaker=TranscriptEntry.SPEAKER_CANDIDATE).count() == 1
        assert TranscriptEntry.objects.filter(interview=interview_obj, speaker=TranscriptEntry.SPEAKER_AI).count() == 1

    @override_settings(CELERY_TASK_ALWAYS_EAGER=True)
    @patch("interviews.services.dialogue_service.NemotronDialogueService.generate_dialogue_turn")
    @patch("integrations.speech.factory.SpeechProviderFactory.get_tts_provider")
    def test_partial_then_final_transcript_consolidation_and_progression(self, mock_get_tts, mock_dialogue, client, interview_obj):
        q1 = InterviewQuestion.objects.create(interview=interview_obj, sequence_number=1, question_text="Explain Python GIL.")
        q2 = InterviewQuestion.objects.create(interview=interview_obj, sequence_number=2, question_text="Explain Postgres MVCC.")

        mock_tts = MagicMock()
        mock_tts.synthesize.return_value = MagicMock(audio_bytes=b"pcm_bytes")
        mock_get_tts.return_value = mock_tts
        mock_dialogue.side_effect = [
            DialogueTurnResponse(message="Thank you. Moving to MVCC.", response_type="question", next_action="continue", related_question_id=q1.id),
            DialogueTurnResponse(message="Thanks for explaining MVCC.", response_type="closing", next_action="complete", related_question_id=q2.id),
        ]

        url = f"/api/v1/interviews/meetstream/transcript/{interview_obj.id}/{interview_obj.meetstream_webhook_token}/"

        with patch("interviews.services.meetstream_service.TranscriptProcessingService.stream_tts_audio_to_meet", return_value=True):
            # 1. Empty transcript ignored
            r_empty = client.post(url, data={"bot_id": interview_obj.meetstream_bot_id, "transcript": "   "}, content_type="application/json")
            assert r_empty.status_code == 200
            assert r_empty.data["status"] == "ignored"
            assert TranscriptEntry.objects.filter(interview=interview_obj).count() == 0

            # 2. Multiple partial updates (end_of_turn=False) -> 1 consolidated row, 0 AI calls
            r_p1 = client.post(
                url,
                data={"bot_id": interview_obj.meetstream_bot_id, "speakerName": "Jane Doe", "speakerId": "c1", "transcript": "The GIL prevents", "end_of_turn": False},
                content_type="application/json",
            )
            r_p2 = client.post(
                url,
                data={"bot_id": interview_obj.meetstream_bot_id, "speakerName": "Jane Doe", "speakerId": "c1", "transcript": "The GIL prevents multiple threads", "end_of_turn": False},
                content_type="application/json",
            )
            assert r_p1.data["entry_id"] == r_p2.data["entry_id"]
            assert mock_dialogue.call_count == 0
            assert TranscriptEntry.objects.filter(interview=interview_obj, speaker=TranscriptEntry.SPEAKER_CANDIDATE).count() == 1

            # 3. Final transcript (end_of_turn=True) -> updates same entry, triggers Q1->Q2 progression ONCE
            r_final = client.post(
                url,
                data={"bot_id": interview_obj.meetstream_bot_id, "speakerName": "Jane Doe", "speakerId": "c1", "transcript": "The GIL prevents multiple threads from running bytecode in parallel.", "end_of_turn": True},
                content_type="application/json",
            )
            assert r_final.data["entry_id"] == r_p1.data["entry_id"]
            assert mock_dialogue.call_count == 1
            assert mock_dialogue.call_args_list[0].kwargs["current_question"] == q1
            cand_rows = TranscriptEntry.objects.filter(interview=interview_obj, speaker=TranscriptEntry.SPEAKER_CANDIDATE)
            assert cand_rows.count() == 1
            assert cand_rows.first().text == "The GIL prevents multiple threads from running bytecode in parallel."

            # 4. Duplicate final webhook -> idempotent, no extra row or AI call
            r_dup = client.post(
                url,
                data={"bot_id": interview_obj.meetstream_bot_id, "speakerName": "Jane Doe", "speakerId": "c1", "transcript": "The GIL prevents multiple threads from running bytecode in parallel.", "end_of_turn": True},
                content_type="application/json",
            )
            assert r_dup.data["entry_id"] == r_final.data["entry_id"]
            assert mock_dialogue.call_count == 1

            # 5. Missing end_of_turn -> processes as separate consecutive candidate turn advancing to Q2
            r_next = client.post(
                url,
                data={"bot_id": interview_obj.meetstream_bot_id, "speakerName": "Jane Doe", "speakerId": "c1", "transcript": "MVCC creates snapshot versions so readers never block writers."},
                content_type="application/json",
            )
            assert r_next.status_code == 200
            assert r_next.data["entry_id"] != r_final.data["entry_id"]
            assert mock_dialogue.call_count == 2
            assert mock_dialogue.call_args_list[1].kwargs["current_question"] == q2
            assert TranscriptEntry.objects.filter(interview=interview_obj, speaker=TranscriptEntry.SPEAKER_CANDIDATE).count() == 2

    def test_transcript_webhook_constant_time_token_validation(self, client, interview_obj):
        # Correct token
        good_url = f"/api/v1/interviews/meetstream/transcript/{interview_obj.id}/{interview_obj.meetstream_webhook_token}/"
        r_good = client.post(good_url, data={"bot_id": interview_obj.meetstream_bot_id, "transcript": "   "}, content_type="application/json")
        assert r_good.status_code == 200

        # Incorrect & malformed non-ASCII tokens
        for bad_tok in ("wrong_secret", "malformed_ünîcødê_tok"):
            bad_url = f"/api/v1/interviews/meetstream/transcript/{interview_obj.id}/{bad_tok}/"
            r_bad = client.post(bad_url, data={"bot_id": interview_obj.meetstream_bot_id, "transcript": "Hello"}, content_type="application/json")
            assert r_bad.status_code == 401

        # Missing token route fails URL resolution cleanly
        with pytest.raises(Resolver404):
            resolve(f"/api/v1/interviews/meetstream/transcript/{interview_obj.id}/")

        # Empty/whitespace/None token rejected safely in verifier
        assert TranscriptProcessingService.verify_webhook_token(interview_obj, "") is False
        assert TranscriptProcessingService.verify_webhook_token(interview_obj, None) is False
        assert TranscriptProcessingService.verify_webhook_token(interview_obj, "bad token") is False

    @override_settings(CELERY_TASK_ALWAYS_EAGER=False, CELERY_BROKER_URL="redis://127.0.0.1:6379/0")
    @patch("interviews.webhook_views.process_live_transcript_turn.apply_async")
    def test_async_partial_does_not_enqueue_celery_until_final(self, mock_apply_async, client, interview_obj):
        url = f"/api/v1/interviews/meetstream/transcript/{interview_obj.id}/{interview_obj.meetstream_webhook_token}/"

        # Partial fragments do not enqueue Celery task
        client.post(
            url,
            data={"bot_id": interview_obj.meetstream_bot_id, "speakerName": "Sai", "transcript": "In my last role", "end_of_turn": False},
            content_type="application/json",
        )
        assert mock_apply_async.call_count == 0

        # Final event enqueues mocked task exactly once
        r_final = client.post(
            url,
            data={"bot_id": interview_obj.meetstream_bot_id, "speakerName": "Sai", "transcript": "In my last role I scaled Postgres.", "end_of_turn": True},
            content_type="application/json",
        )
        assert r_final.status_code == 200
        mock_apply_async.assert_called_once()
        assert TranscriptEntry.objects.filter(interview=interview_obj, speaker=TranscriptEntry.SPEAKER_CANDIDATE).count() == 1

    @override_settings(CELERY_TASK_ALWAYS_EAGER=True)
    @patch("interviews.services.dialogue_service.NemotronDialogueService.generate_dialogue_turn")
    @patch("integrations.speech.factory.SpeechProviderFactory.get_tts_provider")
    def test_single_partial_and_incremental_new_text_consolidation(self, mock_get_tts, mock_dialogue, client, interview_obj):
        InterviewQuestion.objects.create(interview=interview_obj, sequence_number=1, question_text="Tell me about caching.")
        mock_dialogue.return_value = DialogueTurnResponse(
            message="Good caching strategy.",
            response_type="follow_up",
            next_action="follow_up",
        )
        mock_tts = MagicMock()
        mock_tts.synthesize.return_value = MagicMock(audio_bytes=b"pcm_bytes")
        mock_get_tts.return_value = mock_tts

        url = f"/api/v1/interviews/meetstream/transcript/{interview_obj.id}/{interview_obj.meetstream_webhook_token}/"
        with patch("interviews.services.meetstream_service.TranscriptProcessingService.stream_tts_audio_to_meet", return_value=True):
            # Single partial using new_text only
            r1 = client.post(
                url,
                data={"bot_id": interview_obj.meetstream_bot_id, "speakerName": "Claire", "new_text": "We used Redis", "end_of_turn": False},
                content_type="application/json",
            )
            # Final using new_text fragment only (no cumulative transcript field)
            r2 = client.post(
                url,
                data={"bot_id": interview_obj.meetstream_bot_id, "speakerName": "Claire", "new_text": "with read-through caching.", "end_of_turn": True},
                content_type="application/json",
            )

        assert r1.data["entry_id"] == r2.data["entry_id"]
        entry = TranscriptEntry.objects.get(id=r2.data["entry_id"])
        assert entry.speaker == TranscriptEntry.SPEAKER_CANDIDATE
        assert entry.text == "We used Redis with read-through caching."
        assert mock_dialogue.call_count == 1


@pytest.mark.django_db
class TestPhase3FinalEdgeCaseHardening:

    def test_conservative_speaker_classification_fixes(self, client, interview_obj):
        # 1. Candidates named Sai, Claire, generic AI, and generic role descriptions -> candidate
        for candidate_name in ("Sai", "Claire", "Second Interviewer", "AI"):
            role = TranscriptProcessingService.classify_transcript_speaker(
                interview=interview_obj,
                bot_id=interview_obj.meetstream_bot_id,
                speaker_name=candidate_name,
                speaker_id="usr_human_1",
            )
            assert role == TranscriptEntry.SPEAKER_CANDIDATE, f"{candidate_name!r} misclassified as AI!"

        # 2. Second Interviewer IS AI only when explicitly configured as the bot name
        interview_obj.plan_data = {"bot_name": "Second Interviewer"}
        interview_obj.save(update_fields=["plan_data"])
        assert TranscriptProcessingService.classify_transcript_speaker(
            interview=interview_obj,
            bot_id=interview_obj.meetstream_bot_id,
            speaker_name="Second Interviewer",
            speaker_id="usr_custom_bot",
        ) == TranscriptEntry.SPEAKER_AI

        # 3. Exact configured bot name & explicit matching bot ID -> AI
        assert TranscriptProcessingService.classify_transcript_speaker(
            interview=interview_obj,
            bot_id=interview_obj.meetstream_bot_id,
            speaker_name="",
            speaker_id=interview_obj.meetstream_bot_id,
        ) == TranscriptEntry.SPEAKER_AI

        # 4. Mismatched bot ID: rejected by webhook AND conservative candidate in direct classifier
        url = f"/api/v1/interviews/meetstream/transcript/{interview_obj.id}/{interview_obj.meetstream_webhook_token}/"
        r_mismatch = client.post(
            url,
            data={"bot_id": "bot_mismatched_999", "transcript": "Injected text."},
            content_type="application/json",
        )
        assert r_mismatch.status_code == status.HTTP_400_BAD_REQUEST
        assert TranscriptProcessingService.classify_transcript_speaker(
            interview=interview_obj,
            bot_id="bot_mismatched_999",
            speaker_name="Unknown",
            speaker_id="bot_mismatched_999",
        ) == TranscriptEntry.SPEAKER_CANDIDATE

        # 5. Missing and malformed speaker identity -> safe candidate classification without crash
        for bad_name, bad_id in (
            (None, None),
            ("", ""),
            ({"nested": "Second Interviewer"}, ["ai_bot"]),
            (True, {"id": interview_obj.meetstream_bot_id}),
        ):
            assert TranscriptProcessingService.classify_transcript_speaker(
                interview=interview_obj,
                bot_id=interview_obj.meetstream_bot_id,
                speaker_name=bad_name,
                speaker_id=bad_id,
            ) == TranscriptEntry.SPEAKER_CANDIDATE

    def test_incremental_and_cumulative_transcript_overlap_merging(self):
        merge = TranscriptProcessingService._merge_partial_transcript_text

        # 1. Word-boundary overlap in incremental mode (including case variance)
        assert merge("We used Redis", "Redis with caching", is_cumulative=False) == "We used Redis with caching"
        assert merge("We used Redis", "redis with caching", is_cumulative=False) == "We used Redis with caching"

        # 2. Clean non-overlapping incremental append
        assert merge("We used Redis", "with caching", is_cumulative=False) == "We used Redis with caching"

        # 3. Intentional repeated words preserved (never stripped internally or double-collapsed)
        assert merge("I", "really really liked it", is_cumulative=False) == "I really really liked it"
        assert merge("I really really", "liked it", is_cumulative=False) == "I really really liked it"
        assert merge("I really really", "really liked it", is_cumulative=False) == "I really really liked it"

        # 4. Duplicate incremental fragment
        assert merge("We used Redis", "We used Redis", is_cumulative=False) == "We used Redis"
        assert merge("We used Redis with caching", "with caching", is_cumulative=False) == "We used Redis with caching"

        # 5. Cumulative snapshot repeated twice & shorter stale cumulative snapshot
        assert merge("We used Redis.", "We used Redis.", is_cumulative=True) == "We used Redis."
        assert merge("The GIL prevents multiple threads.", "The GIL prevents", is_cumulative=True) == "The GIL prevents multiple threads."
        assert merge("The GIL prevents multiple threads.", "The GIL prevents,", is_cumulative=True) == "The GIL prevents multiple threads."

        # 6. Empty fragments
        assert merge("We used Redis", "", is_cumulative=False) == "We used Redis"
        assert merge("We used Redis", "   ", is_cumulative=False) == "We used Redis"
        assert merge("", "We used Redis", is_cumulative=False) == "We used Redis"

        # 7. Punctuation at overlap boundaries
        assert merge("We used Redis,", "Redis with caching.", is_cumulative=False) == "We used Redis, with caching."
        assert merge("We used Redis", "Redis, with caching.", is_cumulative=False) == "We used Redis, with caching."
        assert merge("Hello, world", "world! How are you?", is_cumulative=False) == "Hello, world! How are you?"
        assert merge("We used Redis, Postgres", "Redis, Postgres, and Kafka.", is_cumulative=False) == "We used Redis, Postgres, and Kafka."

    @override_settings(CELERY_TASK_ALWAYS_EAGER=False, CELERY_BROKER_URL="redis://127.0.0.1:6379/0")
    @patch("interviews.webhook_views.process_live_transcript_turn.apply_async")
    def test_multiple_overlapping_incremental_fragments_and_final_consolidation(self, mock_apply_async, client, interview_obj):
        url = f"/api/v1/interviews/meetstream/transcript/{interview_obj.id}/{interview_obj.meetstream_webhook_token}/"

        # Sequence A: incremental fragments followed by incremental final
        frags = [
            {"new_text": "We used", "end_of_turn": False},
            {"new_text": "used Redis", "end_of_turn": False},
            {"new_text": "Redis with", "end_of_turn": False},
            {"new_text": "with caching.", "end_of_turn": True},
        ]
        entry_ids = []
        for idx, frag in enumerate(frags, start=1):
            resp = client.post(
                url,
                data={
                    "bot_id": interview_obj.meetstream_bot_id,
                    "speakerName": "Sai",
                    "speakerId": "cand_sai",
                    "turn_order": idx,
                    **frag,
                },
                content_type="application/json",
            )
            assert resp.status_code == 200
            entry_ids.append(resp.data["entry_id"])

        assert len(set(entry_ids)) == 1
        mock_apply_async.assert_called_once()
        entry_a = TranscriptEntry.objects.get(id=entry_ids[0])
        assert entry_a.text == "We used Redis with caching."

        # Sequence B: incremental partials followed by cumulative final (turn_order 2 preserved)
        r_p = client.post(
            url,
            data={"bot_id": interview_obj.meetstream_bot_id, "speakerName": "Sai", "speakerId": "cand_sai", "new_text": "I really really", "end_of_turn": False},
            content_type="application/json",
        )
        r_f = client.post(
            url,
            data={"bot_id": interview_obj.meetstream_bot_id, "speakerName": "Sai", "speakerId": "cand_sai", "transcript": "I really really liked it.", "end_of_turn": True},
            content_type="application/json",
        )
        assert r_p.data["entry_id"] == r_f.data["entry_id"]
        assert mock_apply_async.call_count == 2
        entry_b = TranscriptEntry.objects.get(id=r_f.data["entry_id"])
        assert entry_b.text == "I really really liked it."
        assert entry_b.sequence_number > entry_a.sequence_number

    @override_settings(CELERY_TASK_ALWAYS_EAGER=False, CELERY_BROKER_URL="redis://127.0.0.1:6379/0")
    @patch("interviews.services.meetstream_service.TranscriptProcessingService.handle_candidate_interruption")
    @patch("interviews.webhook_views.process_live_transcript_turn.apply_async")
    def test_terminal_interviews_ignore_late_transcript_webhooks(
        self, mock_apply_async, mock_interrupt, client, recruiter_user, candidate_obj, job_obj
    ):
        for terminal_status, orig_bot_id, orig_bot_status in (
            (Interview.STATUS_COMPLETED, "", "done"),
            (Interview.STATUS_CANCELLED, "", "idle"),
            (Interview.STATUS_FAILED, "bot_term_failed_1", "done"),
        ):
            term_int = Interview.objects.create(
                created_by=recruiter_user,
                candidate=candidate_obj,
                job=job_obj,
                status=terminal_status,
                bot_status=orig_bot_status,
                meetstream_bot_id=orig_bot_id or None,
                meetstream_webhook_token=f"tok_term_{terminal_status}_{uuid.uuid4().hex[:6]}",
                is_ai_speaking=False,
            )
            existing_entry = TranscriptEntry.objects.create(
                interview=term_int,
                sequence_number=1,
                speaker=TranscriptEntry.SPEAKER_CANDIDATE,
                text="Prior recorded transcript.",
                timestamp=timezone.now(),
            )
            eval_obj = EvaluationResult.objects.create(
                interview=term_int,
                evaluation_status=EvaluationResult.EVAL_STATUS_INSUFFICIENT,
                evidence_summary="Preserved evaluation history.",
            )

            url = f"/api/v1/interviews/meetstream/transcript/{term_int.id}/{term_int.meetstream_webhook_token}/"
            resp = client.post(
                url,
                data={
                    "bot_id": orig_bot_id or "bot_late_001",
                    "speakerName": "Sai",
                    "transcript": "Late arrival after interview finished.",
                    "end_of_turn": True,
                },
                content_type="application/json",
            )
            assert resp.status_code == 200
            assert resp.data["status"] == "ignored"
            assert resp.data["reason"] == "interview_already_terminal"

            term_int.refresh_from_db()
            assert term_int.status == terminal_status
            assert term_int.bot_status == orig_bot_status
            assert (term_int.meetstream_bot_id or "") == orig_bot_id
            assert TranscriptEntry.objects.filter(interview=term_int).count() == 1
            assert TranscriptEntry.objects.get(interview=term_int).id == existing_entry.id
            assert EvaluationResult.objects.get(interview=term_int).id == eval_obj.id

        assert mock_apply_async.call_count == 0
        assert mock_interrupt.call_count == 0

        # Active interview continues to bind blank bot_id -> in_call and process normally
        active_int = Interview.objects.create(
            created_by=recruiter_user,
            candidate=candidate_obj,
            job=job_obj,
            status=Interview.STATUS_CALLING,
            bot_status="calling",
            meetstream_bot_id=None,
            meetstream_webhook_token=f"tok_active_{uuid.uuid4().hex[:6]}",
        )
        active_url = f"/api/v1/interviews/meetstream/transcript/{active_int.id}/{active_int.meetstream_webhook_token}/"
        r_active = client.post(
            active_url,
            data={"bot_id": "bot_active_001", "speakerName": "Claire", "transcript": "Ready to start.", "end_of_turn": True},
            content_type="application/json",
        )
        assert r_active.status_code == 200
        assert r_active.data["status"] == "accepted"
        active_int.refresh_from_db()
        assert active_int.meetstream_bot_id == "bot_active_001"
        assert active_int.bot_status == "in_call"
        assert mock_apply_async.call_count == 1

