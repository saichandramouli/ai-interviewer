import logging
import dateutil.parser
from datetime import timedelta
from typing import Dict, Any, Tuple, Optional, List
from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from interviews.models import Interview, InterviewQuestion, TranscriptEntry, InterviewEvent
from evaluations.models import EvaluationResult

logger = logging.getLogger(__name__)


_CALLING_STATES = frozenset({
    "calling",
    "joining",
    "joining_call",
    "bot.joining",
    "bot.join_attempt",
    "connecting",
    "active",
    "waitinginlobby",
    "waiting_in_lobby",
    "inwaitingroom",
    "in_waiting_room",
    "bot.in_waiting_room",
})

_IN_CALL_STATES = frozenset({
    "in_call",
    "incall",
    "in_call_recording",
    "recording",
    "in_meeting",
    "inmeeting",
    "bot.inmeeting",
    "bot.in_meeting",
    "bot.in_call_recording",
    "bot.incall",
})

# States explicitly proving the bot was admitted into the live meeting room
# (deliberately excludes standalone 'recording' unless an admitted state was already observed).
_ADMITTED_MEETING_STATES = frozenset({
    "in_call",
    "incall",
    "in_call_recording",
    "in_meeting",
    "inmeeting",
    "bot.inmeeting",
    "bot.in_meeting",
    "bot.in_call_recording",
    "bot.incall",
})


def is_verified_admitted_state(raw_state: Optional[str]) -> bool:
    """
    Returns True only when raw_state explicitly confirms the bot is admitted into the meeting
    (e.g., InMeeting / bot.inmeeting). Standalone 'Recording' alone does not prove admission.
    """
    if not raw_state or not isinstance(raw_state, str):
        return False
    norm_key = raw_state.strip().lower().replace("-", "_").replace(" ", "_")
    return norm_key in _ADMITTED_MEETING_STATES

_TERMINAL_DONE_STATES = frozenset({
    "done",
    "stopped",
    "ended",
    "call_ended",
    "left",
    "completed",
    "finished",
    "bot.stopped",
    "bot.ended",
    "bot.left",
    "bot.terminated",
})

_TERMINAL_FAILED_STATES = frozenset({
    "fatal",
    "failed",
    "error",
    "denied",
    "notallowed",
    "not_allowed",
    "kicked",
    "rejected",
    "timeout",
    "bot.failed",
    "bot.error",
    "bot.denied",
    "bot.kicked",
    "bot.notallowed",
    "bot.not_allowed",
})


def _extract_semantic_lifecycle_token(value: Any, *, allow_generic_wrapper: bool = False) -> Optional[str]:
    """
    Returns a non-numeric semantic lifecycle token, ignoring numeric HTTP status codes
    such as 200 or "200" and optionally skipping generic "bot.status_changed" wrappers.
    """
    if value is None or isinstance(value, (bool, int, float, dict, list)):
        return None
    text = str(value).strip()
    if not text or text.isdigit():
        return None
    if not allow_generic_wrapper and text.lower() in ("bot.status_changed", "status_changed"):
        return None
    return text


def normalize_meetstream_lifecycle_state(payload: Dict[str, Any]) -> Tuple[Optional[str], str, Optional[str]]:
    """
    Deterministically extracts and normalizes MeetStream bot lifecycle state from
    webhook or GET /status payloads without ever treating HTTP status_code ints as states.

    Priority order:
      1. bot_event (e.g. bot.kicked)
      2. bot_status (e.g. InMeeting, WaitingInLobby, Stopped, Ended, Error)
      3. status (e.g. done, stopped, notallowed)
      4. event when specific (e.g. bot.stopped, bot.inmeeting, bot.failed)
      5. status_code only when it is a non-numeric string (legacy tests: "done", "fatal")
      6. Nested data dict fields in the same order

    Returns:
      (raw_state, category, mapped_bot_status)
      where category in {"calling", "in_call", "terminal_done", "terminal_failed", "unknown", "missing"}.
    """
    if not isinstance(payload, dict):
        return None, "missing", None

    nested = payload.get("data") if isinstance(payload.get("data"), dict) else {}
    candidates = [
        _extract_semantic_lifecycle_token(payload.get("bot_event")),
        _extract_semantic_lifecycle_token(payload.get("bot_status")),
        _extract_semantic_lifecycle_token(payload.get("status")),
        _extract_semantic_lifecycle_token(payload.get("event")),
        _extract_semantic_lifecycle_token(payload.get("status_code")),
        _extract_semantic_lifecycle_token(nested.get("bot_event")),
        _extract_semantic_lifecycle_token(nested.get("bot_status")),
        _extract_semantic_lifecycle_token(nested.get("status")),
        _extract_semantic_lifecycle_token(nested.get("event")),
        _extract_semantic_lifecycle_token(nested.get("status_code")),
    ]

    raw_state = next((c for c in candidates if c is not None), None)
    if raw_state is None:
        return None, "missing", None

    norm_key = raw_state.strip().lower().replace("-", "_").replace(" ", "_")
    if norm_key in _TERMINAL_FAILED_STATES:
        return raw_state, "terminal_failed", "failed"
    if norm_key in _TERMINAL_DONE_STATES:
        return raw_state, "terminal_done", "done"
    if norm_key in _IN_CALL_STATES:
        return raw_state, "in_call", "in_call"
    if norm_key in _CALLING_STATES:
        return raw_state, "calling", "calling"
    return raw_state, "unknown", None

class InterviewCompletionClassifier:
    """
    Evaluates whether an interview concluded normally or terminated prematurely.
    Requires concrete evidence:
      1. Intended questions delivered.
      2. Candidate responses recorded for questions.
      3. Closing sequence completed.
      4. No premature termination indicators.
    """

    @classmethod
    def classify_interview_state(cls, interview: Interview) -> Dict[str, Any]:
        """
        Analyzes the interview transcripts, questions, and plan data to determine
        completion status.
        """
        questions = list(interview.questions.order_by('sequence_number'))
        total_questions = len(questions)

        transcripts = list(interview.transcripts.order_by('sequence_number'))
        ai_entries = [t for t in transcripts if t.speaker == TranscriptEntry.SPEAKER_AI]
        candidate_entries = [t for t in transcripts if t.speaker == TranscriptEntry.SPEAKER_CANDIDATE]

        candidate_words = sum(len(t.text.strip().split()) for t in candidate_entries if t.text.strip())

        # Check closing sequence: look for closing indicators in the final AI utterances
        closing_indicators = ["concludes our technical interview", "have a wonderful rest", "thank you very much for your time", "good luck", "concludes our interview", "next steps shortly"]
        has_closing = False
        if ai_entries:
            last_few_ai = " ".join(t.text.lower() for t in ai_entries[-3:])
            has_closing = any(ind in last_few_ai for ind in closing_indicators)

        # Estimate question coverage:
        # Check if questions or turns progressed through the planned questions
        # Also check plan_data if marked
        plan_data = interview.plan_data or {}
        is_premature_flag = plan_data.get('premature_termination', False)

        # Questions delivered: either by turn tracking or AI questions matching
        # Candidate responses: candidate must have answered each core question (or at least 2 utterances with substance)
        # If there are questions defined, ensure AI delivered questions and candidate replied
        enough_turns = len(candidate_entries) >= (total_questions if total_questions > 0 else 3)
        enough_words = candidate_words >= 100  # substantive responses

        is_completed = (
            not is_premature_flag and
            has_closing and
            total_questions > 0 and
            enough_turns and
            enough_words
        )

        reason = ""
        if is_completed:
            reason = "Interview completed all questions and closing sequence normally."
        elif is_premature_flag:
            reason = plan_data.get('termination_reason', 'Marked as prematurely terminated.')
        elif not has_closing:
            reason = "Session ended without standard AI closing statement."
        elif candidate_words < 50:
            reason = f"Candidate response insufficient ({candidate_words} words)."
        elif not enough_turns:
            reason = f"Fewer candidate responses ({len(candidate_entries)}) than required questions ({total_questions})."
        else:
            reason = "Incomplete interview progression."

        return {
            "is_completed": is_completed,
            "has_closing": has_closing,
            "candidate_words": candidate_words,
            "candidate_turn_count": len(candidate_entries),
            "ai_turn_count": len(ai_entries),
            "total_questions": total_questions,
            "reason": reason,
        }

    @classmethod
    def _cleanup_terminal_interview_locked(cls, int_obj: Interview, bot_status: str) -> None:
        """
        Idempotently clears active AI speaking state, cancels pending playback ownership,
        and invalidates any pending greeting claim while holding select_for_update() on Interview.
        Preserves interview status and evaluation behavior.
        """
        if int_obj.is_ai_speaking:
            int_obj.is_ai_speaking = False
            int_obj.save(update_fields=["is_ai_speaking", "updated_at"])

        pending_playbacks = InterviewEvent.objects.select_for_update().filter(
            interview=int_obj,
            event_type="ai_audio_playback",
            processing_status=InterviewEvent.STATUS_PENDING,
        )
        for pb_evt in pending_playbacks:
            payload = dict(pb_evt.payload or {})
            payload.update({
                "interrupted": True,
                "terminal_cancelled": True,
                "stage": "terminal_cancelled",
                "reason": f"interview_terminal_{bot_status}",
            })
            pb_evt.payload = payload
            pb_evt.processing_status = InterviewEvent.STATUS_IGNORED
            pb_evt.save(update_fields=["payload", "processing_status"])

        InterviewEvent.objects.filter(
            interview=int_obj,
            idempotency_key=f"initial_greeting_{int_obj.id}",
            processing_status=InterviewEvent.STATUS_PENDING,
        ).update(
            processing_status=InterviewEvent.STATUS_FAILED,
            error_message=f"Cancelled due to terminal bot status: {bot_status}",
        )

    @classmethod
    def _cleanup_terminal_transport(cls, interview_id: str) -> None:
        """
        Best-effort post-transaction cleanup: sends halt signal to any connected consumer,
        unregisters in-memory bridge, and purges Redis WebSocket presence / group entries.
        """
        try:
            from asgiref.sync import async_to_sync
            from channels.layers import get_channel_layer
            from interviews.consumers import MeetStreamBridgeManager
            from interviews.services.ws_presence import clear_ws_presence_and_group

            bridge = MeetStreamBridgeManager.get_bridge(interview_id)
            if bridge:
                MeetStreamBridgeManager.unregister(interview_id, getattr(bridge, "bot_id", None), consumer=bridge)
                if hasattr(bridge, "interrupt_playback"):
                    try:
                        async_to_sync(bridge.interrupt_playback)()
                    except Exception:
                        pass

            channel_layer = get_channel_layer()
            if channel_layer:
                group_name = f"meetstream_bridge_{interview_id}"
                if not hasattr(channel_layer, "groups") or group_name in channel_layer.groups:
                    try:
                        async_to_sync(channel_layer.group_send)(
                            group_name,
                            {
                                "type": "meetstream.audio.interrupt",
                                "interview_id": interview_id,
                                "reason": "interview_terminal",
                            },
                        )
                    except Exception:
                        pass
            clear_ws_presence_and_group(interview_id, channel_layer=channel_layer)
        except Exception as err:
            logger.debug("Non-fatal terminal transport cleanup note for interview %s: %s", interview_id, err)

    @classmethod
    def reconcile_terminal_status(
        cls,
        interview: Interview,
        bot_status: str = 'done',
        event_timestamp=None,
    ) -> Tuple[str, str]:
        """
        Determines the appropriate interview.status and handles evaluation generation or
        insufficient_data evaluation creation without calling Nemotron.
        Also performs idempotent terminal cleanup of AI speaking state and pending playbacks.
        Returns: (interview_status, eval_status)
        """
        should_trigger_eval = False
        result_tuple: Tuple[str, str]

        with transaction.atomic():
            int_obj = Interview.objects.select_for_update().get(id=interview.id)

            if int_obj.status in (Interview.STATUS_COMPLETED, Interview.STATUS_CANCELLED, Interview.STATUS_FAILED):
                update_fields = []
                if int_obj.bot_status not in ("done", "failed") and bot_status in ("done", "failed"):
                    int_obj.bot_status = bot_status
                    update_fields.append("bot_status")
                if int_obj.is_ai_speaking:
                    int_obj.is_ai_speaking = False
                    update_fields.append("is_ai_speaking")
                if update_fields:
                    update_fields.append("updated_at")
                    int_obj.save(update_fields=update_fields)

                cls._cleanup_terminal_interview_locked(int_obj, bot_status)

                eval_status = EvaluationResult.EVAL_STATUS_COMPLETED
                existing_eval = EvaluationResult.objects.filter(interview=int_obj).first()
                if existing_eval:
                    eval_status = existing_eval.evaluation_status
                result_tuple = (int_obj.status, eval_status)
            else:
                classification = cls.classify_interview_state(int_obj)

                # Bot status is always updated to the terminal status (e.g. 'done' or 'failed')
                int_obj.bot_status = bot_status
                int_obj.is_ai_speaking = False

                if classification["is_completed"]:
                    if int_obj.status in Interview.ALLOWED_TRANSITIONS.get(int_obj.status, []):
                        int_obj.transition_to(Interview.STATUS_COMPLETED)
                    else:
                        int_obj.status = Interview.STATUS_COMPLETED

                    if event_timestamp and not int_obj.ended_at:
                        int_obj.ended_at = event_timestamp

                    int_obj.save(update_fields=['status', 'bot_status', 'is_ai_speaking', 'ended_at', 'updated_at'])
                    cls._cleanup_terminal_interview_locked(int_obj, bot_status)
                    should_trigger_eval = True
                    result_tuple = (Interview.STATUS_COMPLETED, EvaluationResult.EVAL_STATUS_PROCESSING)
                else:
                    # Premature termination -> status = failed
                    if int_obj.status != Interview.STATUS_FAILED:
                        int_obj.status = Interview.STATUS_FAILED

                    plan_data = int_obj.plan_data or {}
                    plan_data['premature_termination'] = True
                    plan_data['termination_reason'] = classification['reason']
                    int_obj.plan_data = plan_data
                    int_obj.save(update_fields=['status', 'bot_status', 'is_ai_speaking', 'plan_data', 'updated_at'])
                    cls._cleanup_terminal_interview_locked(int_obj, bot_status)

                    # Record or update EvaluationResult with insufficient_data without Nemotron
                    # Ensure existing reviewed or completed evaluation is never overwritten
                    existing_eval = EvaluationResult.objects.filter(interview=int_obj).first()
                    if not existing_eval or existing_eval.evaluation_status != EvaluationResult.EVAL_STATUS_COMPLETED:
                        EvaluationResult.objects.update_or_create(
                            interview=int_obj,
                            defaults={
                                'evaluation_status': EvaluationResult.EVAL_STATUS_INSUFFICIENT,
                                'review_status': EvaluationResult.STATUS_PENDING,
                                'overall_score': None,
                                'competency_scores': {},
                                'strengths': [],
                                'improvement_areas': [f"Premature termination: {classification['reason']}"],
                                'evidence_summary': (
                                    f"INCONCLUSIVE - INSUFFICIENT INTERVIEW DATA - RESCHEDULE\n\n"
                                    f"Reason: {classification['reason']}. "
                                    f"Candidate responses recorded: {classification['candidate_words']} words across "
                                    f"{classification['candidate_turn_count']} turns."
                                ),
                            }
                        )
                    result_tuple = (Interview.STATUS_FAILED, EvaluationResult.EVAL_STATUS_INSUFFICIENT)

        cls._cleanup_terminal_transport(str(interview.id))
        if should_trigger_eval:
            from evaluations.tasks import generate_evaluation_task
            generate_evaluation_task.delay(str(interview.id))
        return result_tuple


def detect_interrupted_dispatches(
    *,
    stale_after_seconds: Optional[int] = None,
    record_audit_event: bool = True,
    now: Optional[Any] = None,
) -> Dict[str, Any]:
    """
    Detects interviews stuck in bot_status='calling' without a persisted meetstream_bot_id
    (for example, after a crash between claiming 'calling' and saving the provider bot ID).

    Safety guarantees:
    - Never modifies Interview records or resets bot_status to 'idle'.
    - Never infers remote bot absence from a missing local bot ID.
    - Never calls external provider APIs or enqueues Celery tasks.
    - Never exposes webhook tokens or secrets in returned payloads or audit events.
    """
    threshold = int(
        stale_after_seconds
        if stale_after_seconds is not None
        else getattr(settings, "DISPATCH_STALE_CALLING_SECONDS", 300)
    )
    current_time = now or timezone.now()

    missing_id_interviews = (
        Interview.objects.filter(bot_status="calling")
        .filter(Q(meetstream_bot_id__isnull=True) | Q(meetstream_bot_id=""))
        .order_by("updated_at")
    )

    recent_records: List[Dict[str, Any]] = []
    stale_records: List[Dict[str, Any]] = []

    for interview in missing_id_interviews:
        ref_time = interview.updated_at or interview.created_at or current_time
        age_seconds = max(0.0, (current_time - ref_time).total_seconds())
        is_stale = age_seconds >= threshold

        entry = {
            "interview_id": str(interview.id),
            "status": interview.status,
            "bot_status": interview.bot_status,
            "created_at": interview.created_at.isoformat() if interview.created_at else None,
            "updated_at": interview.updated_at.isoformat() if interview.updated_at else None,
            "age_seconds": round(age_seconds, 2),
            "requires_manual_reconciliation": is_stale,
        }

        if is_stale:
            stale_records.append(entry)
            if record_audit_event:
                updated_marker = interview.updated_at.isoformat() if interview.updated_at else "unknown"
                InterviewEvent.objects.get_or_create(
                    interview=interview,
                    idempotency_key=f"manual_reconciliation_required_{interview.id}_{updated_marker}",
                    defaults={
                        "event_type": "dispatch_manual_reconciliation_required",
                        "processing_status": InterviewEvent.STATUS_FAILED,
                        "error_message": (
                            f"Interview remained in bot_status='calling' with no meetstream_bot_id "
                            f"for {int(age_seconds)}s (threshold={threshold}s). Manual provider-side "
                            f"verification required before any retry."
                        ),
                        "payload": {
                            "interview_id": str(interview.id),
                            "bot_status": interview.bot_status,
                            "updated_at": entry["updated_at"],
                            "age_seconds": entry["age_seconds"],
                            "threshold_seconds": threshold,
                            "requires_manual_reconciliation": True,
                        },
                    },
                )
            logger.warning(
                "Interrupted dispatch detected requiring manual reconciliation: interview_id=%s age_seconds=%.1f updated_at=%s",
                interview.id,
                age_seconds,
                entry["updated_at"],
            )
        else:
            recent_records.append(entry)

    return {
        "threshold_seconds": threshold,
        "checked_at": current_time.isoformat(),
        "total_missing_id_calling": len(recent_records) + len(stale_records),
        "recent": recent_records,
        "stale_manual_reconciliation_required": stale_records,
    }
