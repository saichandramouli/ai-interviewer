import os
import logging
import dateutil.parser
from django.conf import settings
from django.db import transaction
from django.utils import timezone
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework import status
from rest_framework.permissions import AllowAny

from interviews.models import Interview, InterviewEvent, TranscriptEntry
from interviews.services.lifecycle_service import (
    InterviewCompletionClassifier,
    is_verified_admitted_state,
    normalize_meetstream_lifecycle_state,
)
from interviews.services.meetstream_service import TranscriptProcessingService
from interviews.tasks import process_live_transcript_turn, trigger_initial_ai_greeting

logger = logging.getLogger(__name__)


def _parse_event_timestamp(payload: dict):
    nested = payload.get("data") if isinstance(payload.get("data"), dict) else {}
    ts_str = payload.get("timestamp") or nested.get("updated_at")
    if ts_str:
        try:
            return dateutil.parser.isoparse(ts_str)
        except Exception:
            return timezone.now()
    return timezone.now()


class MeetStreamLiveTranscriptWebhookView(APIView):
    """
    Public webhook receiver for MeetStream native live transcription.
    Secured by unique per-interview webhook secret tokens in the URL path.
    Endpoint: /api/v1/interviews/meetstream/transcript/<uuid:interview_id>/<str:token>/
    """
    permission_classes = [AllowAny]
    authentication_classes = []

    def post(self, request, interview_id, token):
        # 1. Authenticate secret token against Interview record using constant-time comparison
        try:
            interview = Interview.objects.get(id=interview_id)
        except Interview.DoesNotExist:
            logger.warning("Live transcript webhook rejected: Interview %s not found.", interview_id)
            return Response({"error": "Interview not found."}, status=status.HTTP_404_NOT_FOUND)

        if not TranscriptProcessingService.verify_webhook_token(interview, token):
            logger.warning("Live transcript webhook rejected: Invalid token for interview %s.", interview_id)
            return Response({"error": "Unauthorized webhook token."}, status=status.HTTP_401_UNAUTHORIZED)

        payload = request.data
        if not isinstance(payload, dict):
            return Response({"error": "Invalid JSON payload."}, status=status.HTTP_400_BAD_REQUEST)

        raw_bot_id = payload.get("bot_id")
        if not isinstance(raw_bot_id, str) or not raw_bot_id.strip():
            return Response({"error": "Missing bot_id in payload."}, status=status.HTTP_400_BAD_REQUEST)
        bot_id = raw_bot_id.strip()

        terminal_statuses = (
            Interview.STATUS_COMPLETED,
            Interview.STATUS_FAILED,
            Interview.STATUS_CANCELLED,
        )

        # Validate bot_id mapping and terminal-interview protection atomically
        with transaction.atomic():
            locked_interview = Interview.objects.select_for_update().get(id=interview_id)

            if locked_interview.meetstream_bot_id and locked_interview.meetstream_bot_id.strip() != bot_id:
                logger.warning(
                    "Bot ID mismatch for interview %s: received %s, expected %s",
                    interview_id, bot_id, locked_interview.meetstream_bot_id
                )
                return Response({"error": "Bot ID mismatch."}, status=status.HTTP_400_BAD_REQUEST)

            if locked_interview.status in terminal_statuses:
                logger.info(
                    "Live transcript webhook ignored: interview %s is already terminal (%s).",
                    interview_id, locked_interview.status,
                )
                return Response(
                    {
                        "status": "ignored",
                        "reason": "interview_already_terminal",
                        "interview_status": locked_interview.status,
                        "bot_status": locked_interview.bot_status,
                    },
                    status=status.HTTP_200_OK,
                )

            if not locked_interview.meetstream_bot_id:
                locked_interview.meetstream_bot_id = bot_id
                locked_interview.bot_status = 'in_call'
                locked_interview.save(update_fields=['meetstream_bot_id', 'bot_status', 'updated_at'])

            interview = locked_interview

        # Extract text: MeetStream sends cumulative 'transcript' / 'utterance' or delta 'new_text'
        cum_raw = payload.get("transcript") if payload.get("transcript") not in (None, "") else payload.get("utterance")
        new_raw = payload.get("new_text")
        if isinstance(cum_raw, str) and cum_raw.strip():
            text = cum_raw.strip()
            is_cumulative = True
        elif isinstance(new_raw, str) and new_raw.strip():
            text = new_raw.strip()
            is_cumulative = False
        else:
            # Empty utterance ping; acknowledge HTTP 200 without creating empty entry
            return Response({"status": "ignored", "reason": "empty_text"}, status=status.HTTP_200_OK)

        raw_speaker_name = payload.get("speakerName") if payload.get("speakerName") is not None else payload.get("speaker_name")
        speaker_name = str(raw_speaker_name).strip() if raw_speaker_name is not None else ""
        raw_speaker_id = payload.get("speakerId") if payload.get("speakerId") is not None else payload.get("speaker_id")
        speaker_id = str(raw_speaker_id).strip() if raw_speaker_id is not None else ""
        turn_order = payload.get("turn_order")

        raw_is_final = payload.get("is_final")
        is_final = True if raw_is_final is None else bool(raw_is_final)
        if "end_of_turn" in payload and payload.get("end_of_turn") is not None:
            end_of_turn = bool(payload.get("end_of_turn"))
        else:
            end_of_turn = is_final

        parsed_ts = _parse_event_timestamp(payload)

        # Ingest transcript entry (consolidates partial candidate buffers cleanly)
        entry = TranscriptProcessingService.ingest_transcript_event(
            interview=interview,
            bot_id=bot_id,
            transcript_text=text,
            speaker_name=speaker_name,
            speaker_id=speaker_id,
            timestamp_dt=parsed_ts,
            turn_order=turn_order,
            is_final=is_final,
            end_of_turn=end_of_turn,
            is_cumulative=is_cumulative,
        )

        # Refresh speaking state and trigger filtered/debounced interruption if candidate speaks meaningfully during AI turn
        if entry.speaker == TranscriptEntry.SPEAKER_CANDIDATE:
            interview.refresh_from_db(fields=["is_ai_speaking"])
            if interview.is_ai_speaking:
                TranscriptProcessingService.handle_candidate_interruption(
                    str(interview.id),
                    utterance_text=entry.text,
                    transcript_entry_id=entry.id,
                )

        # Trigger AI turn processing ONLY when candidate turn ends and entry is not already processed
        if entry.speaker == TranscriptEntry.SPEAKER_CANDIDATE and end_of_turn and not entry.is_processed:
            # Check if Celery/Redis is explicitly disabled or offline to prevent connection hangs
            redis_offline = getattr(settings, "CELERY_TASK_ALWAYS_EAGER", False) or not getattr(settings, "CELERY_BROKER_URL", None)
            if not redis_offline:
                debounce_seconds = float(getattr(settings, "MEETSTREAM_CANDIDATE_DEBOUNCE_SECONDS", 0.8))
                try:
                    apply_kwargs = {"args": [str(interview.id), entry.id], "retry": False, "timeout": 2.0}
                    if debounce_seconds > 0:
                        apply_kwargs["countdown"] = debounce_seconds
                    process_live_transcript_turn.apply_async(**apply_kwargs)
                except Exception as task_err:
                    logger.warning("Could not enqueue celery turn processing (falling back to synchronous): %s", str(task_err))
                    TranscriptProcessingService.process_candidate_turn(str(interview.id), entry.id)
            else:
                logger.info("Directly executing candidate turn processing synchronously.")
                TranscriptProcessingService.process_candidate_turn(str(interview.id), entry.id)

        return Response({"status": "accepted", "entry_id": entry.id}, status=status.HTTP_200_OK)


class MeetStreamLifecycleWebhookView(APIView):
    """
    Public webhook receiver for MeetStream bot lifecycle callbacks.
    Configured via create_bot's callback_url or workspace webhooks.
    Secured by per-interview token or signing secret.
    Endpoint: /api/v1/interviews/meetstream/events/<uuid:interview_id>/<str:token>/
    """
    permission_classes = [AllowAny]
    authentication_classes = []

    def post(self, request, interview_id, token):
        # 1. Authenticate token using constant-time comparison
        try:
            interview = Interview.objects.get(id=interview_id)
        except Interview.DoesNotExist:
            logger.warning("Lifecycle webhook rejected: Interview %s not found.", interview_id)
            return Response({"error": "Interview not found."}, status=status.HTTP_404_NOT_FOUND)

        if not TranscriptProcessingService.verify_webhook_token(interview, token):
            logger.warning("Lifecycle webhook rejected: Invalid token for interview %s.", interview_id)
            return Response({"error": "Unauthorized webhook token."}, status=status.HTTP_401_UNAUTHORIZED)

        payload = request.data
        if not isinstance(payload, dict):
            return Response({"error": "Invalid JSON payload."}, status=status.HTTP_400_BAD_REQUEST)

        bot_id = str(payload.get("bot_id") or "").strip()
        if not bot_id:
            return Response({"error": "Missing bot_id in payload."}, status=status.HTTP_400_BAD_REQUEST)

        if interview.meetstream_bot_id and interview.meetstream_bot_id.strip() != bot_id:
            logger.warning(
                "Lifecycle webhook bot ID mismatch for interview %s: received %s, expected %s",
                interview_id, bot_id, interview.meetstream_bot_id
            )
            return Response({"error": "Bot ID mismatch."}, status=status.HTTP_400_BAD_REQUEST)

        raw_state, phase, mapped_bot_status = normalize_meetstream_lifecycle_state(payload)
        if phase == "missing" or not raw_state:
            return Response({"error": "Missing lifecycle status in payload."}, status=status.HTTP_400_BAD_REQUEST)

        nested = payload.get("data") if isinstance(payload.get("data"), dict) else {}
        ts_raw = payload.get("timestamp") or nested.get("updated_at")
        event_key = str(payload.get("event_id") or f"{bot_id}_{raw_state}_{ts_raw or ''}").strip()[:255]
        parsed_ts = _parse_event_timestamp(payload)

        should_trigger_greeting = False
        with transaction.atomic():
            int_obj = Interview.objects.select_for_update().get(id=interview_id)

            if InterviewEvent.objects.filter(interview=int_obj, idempotency_key=event_key).exists():
                logger.info("Lifecycle webhook duplicate skipped for interview %s (key=%s)", interview_id, event_key)
                return Response({"status": "duplicate_ignored", "event_key": event_key}, status=status.HTTP_200_OK)

            if not int_obj.meetstream_bot_id:
                int_obj.meetstream_bot_id = bot_id
                int_obj.save(update_fields=["meetstream_bot_id", "updated_at"])

            if phase == "unknown":
                InterviewEvent.objects.create(
                    interview=int_obj,
                    event_type="meetstream_unknown",
                    idempotency_key=event_key,
                    processing_status=InterviewEvent.STATUS_IGNORED,
                    payload=payload,
                )
                return Response(
                    {"status": "ignored", "reason": "unknown_lifecycle_state", "bot_status": int_obj.bot_status},
                    status=status.HTTP_200_OK,
                )

            is_terminal = int_obj.status in (
                Interview.STATUS_COMPLETED,
                Interview.STATUS_FAILED,
                Interview.STATUS_CANCELLED,
            )

            if phase == "calling":
                if not is_terminal and int_obj.bot_status != "in_call":
                    int_obj.bot_status = "calling"
                    int_obj.save(update_fields=["bot_status", "updated_at"])
            elif phase == "in_call":
                if not is_terminal:
                    admitted_event = is_verified_admitted_state(raw_state)
                    already_admitted = TranscriptProcessingService.has_confirmed_meeting_admission(str(int_obj.id))
                    if admitted_event or already_admitted:
                        int_obj.bot_status = "in_call"
                        if not int_obj.started_at:
                            int_obj.started_at = parsed_ts
                        if int_obj.status in (Interview.STATUS_SCHEDULED, Interview.STATUS_CALLING):
                            int_obj.status = Interview.STATUS_IN_PROGRESS
                        int_obj.save(update_fields=["bot_status", "started_at", "status", "updated_at"])

                        should_trigger_greeting = TranscriptProcessingService.record_meeting_admission_locked(
                            locked_interview=int_obj,
                            bot_id=bot_id,
                            raw_state=raw_state,
                            event_timestamp=parsed_ts,
                        )
                    else:
                        logger.info(
                            "Lifecycle state %r received for interview %s without verified meeting admission; holding greeting.",
                            raw_state, interview_id,
                        )
            elif phase in ("terminal_done", "terminal_failed") and mapped_bot_status:
                InterviewCompletionClassifier.reconcile_terminal_status(
                    interview=int_obj,
                    bot_status=mapped_bot_status,
                    event_timestamp=parsed_ts,
                )
                int_obj.refresh_from_db(fields=["bot_status", "status"])

            safe_event_type = f"meetstream_{raw_state.lower().replace(' ', '_')[:80]}"
            InterviewEvent.objects.create(
                interview=int_obj,
                event_type=safe_event_type,
                idempotency_key=event_key,
                processing_status=InterviewEvent.STATUS_PROCESSED,
                payload=payload,
            )

        greeting_triggered = False
        if should_trigger_greeting:
            if TranscriptProcessingService.has_active_websocket_bridge_in_redis(str(interview_id)):
                try:
                    trigger_initial_ai_greeting.delay(str(interview_id))
                    greeting_triggered = True
                    logger.info(
                        "Enqueued InMeeting initial AI greeting for interview %s (bot=%s)",
                        interview_id, bot_id,
                    )
                except Exception as greet_err:
                    TranscriptProcessingService.release_greeting_dispatch_claim(str(interview_id))
                    logger.warning(
                        "Failed to enqueue InMeeting greeting for interview %s: %s",
                        interview_id, greet_err,
                    )
            else:
                TranscriptProcessingService.release_greeting_dispatch_claim(str(interview_id))
                logger.info(
                    "InMeeting received for interview %s without active Redis WebSocket presence; holding greeting trigger.",
                    interview_id,
                )

        return Response(
            {
                "status": "processed",
                "bot_status": int_obj.bot_status,
                "greeting_triggered": greeting_triggered,
            },
            status=status.HTTP_200_OK,
        )
