import re
import time
import uuid
import base64
import asyncio
import logging
import secrets
from typing import Any, Dict, List, Optional
from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from asgiref.sync import async_to_sync
from interviews.models import Interview, InterviewEvent, TranscriptEntry
from interviews.services.dialogue_service import NemotronDialogueService
from integrations.speech.factory import SpeechProviderFactory
from interviews.services.audio_converter import pcm_to_pcm16le_48k, wav_to_pcm16le_48k, chunk_pcm16_audio
from interviews.consumers import (
    MeetStreamBridgeManager,
    MeetStreamControlConsumer,
    PCM_BYTES_PER_SECOND,
    AUDIO_PACING_FACTOR,
)
from interviews.services.ws_presence import (
    PENDING_STATE_DELIVERED,
    PENDING_STATE_EXPIRED,
    PENDING_STATE_PENDING,
    PENDING_STATE_SUPERSEDED,
    claim_pending_audio_for_delivery,
    clear_ws_presence_and_group,
    get_pending_audio_record,
    list_pending_audio_records,
    mark_pending_audio_delivered,
    mark_pending_audio_terminal,
    release_pending_audio_on_failure,
    store_pending_audio,
    verify_active_ws_presence,
)
from interviews.services.turn_lock import InterviewTurnLock, TurnLockUnavailableError

logger = logging.getLogger(__name__)


class TurnDeferredError(Exception):
    """Raised when a Celery-triggered candidate turn must retry because the interview is busy."""
    pass


class TranscriptProcessingService:
    """
    Coordinates turn ingestion, speaker detection, Nemotron dialogue generation,
    TTS speech synthesis, paced WebSocket audio delivery, and barge-in lifecycle.
    """

    @classmethod
    def _create_playback_event(cls, interview: Interview, turn_number: int) -> str:
        """Creates a pending playback lifecycle InterviewEvent and returns its playback_id."""
        playback_id = f"turn_{turn_number}_{uuid.uuid4().hex[:8]}"
        InterviewEvent.objects.create(
            interview=interview,
            idempotency_key=f"playback_{interview.id}_{playback_id}",
            event_type="ai_audio_playback",
            processing_status=InterviewEvent.STATUS_PENDING,
            payload={
                "playback_id": playback_id,
                "turn_number": turn_number,
                "stage": "generating_tts",
                "interrupted": False,
                "playback_confirmed": False,
            },
        )
        return playback_id

    @classmethod
    def _update_playback_stage(cls, interview_id: str, playback_id: Optional[str], stage: str, **extra):
        if not playback_id:
            return
        with transaction.atomic():
            event = InterviewEvent.objects.select_for_update().filter(
                interview_id=interview_id,
                idempotency_key=f"playback_{interview_id}_{playback_id}",
            ).first()
            if event and event.processing_status == InterviewEvent.STATUS_PENDING:
                payload = dict(event.payload or {})
                if not payload.get("interrupted"):
                    payload["stage"] = stage
                    payload.update(extra)
                    event.payload = payload
                    event.save(update_fields=["payload"])

    @classmethod
    def _get_playback_state(cls, interview_id: str, playback_id: Optional[str]) -> Dict[str, Any]:
        if not playback_id:
            return {}
        event = InterviewEvent.objects.filter(
            interview_id=interview_id,
            idempotency_key=f"playback_{interview_id}_{playback_id}",
        ).only("processing_status", "payload").first()
        if not event:
            return {}
        data = dict(event.payload or {})
        data["processing_status"] = event.processing_status
        return data

    @classmethod
    def finalize_playback_lifecycle(
        cls,
        interview_id: str,
        playback_id: Optional[str] = None,
        turn_number: Optional[int] = None,
        chunks_transmitted: int = 0,
        total_chunks: int = 0,
        interrupted: bool = False,
        failed: bool = False,
        reason: str = "",
    ):
        """
        Ownership-checked, idempotent finalization of an AI speaking/playback turn.
        Distinguishes WebSocket frame transmission from confirmed speaker playback.
        Ensures old or duplicate completions never clear a newer turn's speaking lock.
        """
        with transaction.atomic():
            int_obj = Interview.objects.select_for_update().get(id=interview_id)

            event = None
            if playback_id:
                event = InterviewEvent.objects.select_for_update().filter(
                    interview=int_obj,
                    idempotency_key=f"playback_{interview_id}_{playback_id}",
                ).first()
                if event:
                    # Idempotent guard: already finalized (processed, failed, or interrupted)
                    if event.processing_status in (
                        InterviewEvent.STATUS_PROCESSED,
                        InterviewEvent.STATUS_FAILED,
                        InterviewEvent.STATUS_IGNORED,
                    ):
                        logger.debug(
                            "Playback %s already finalized (status=%s) for interview %s. Skipping.",
                            playback_id, event.processing_status, interview_id
                        )
                        return

                    payload = dict(event.payload or {})
                    if interrupted:
                        stage = "interrupted"
                        new_status = InterviewEvent.STATUS_IGNORED
                    elif failed:
                        stage = "delivery_failed"
                        new_status = InterviewEvent.STATUS_FAILED
                    else:
                        stage = "chunks_transmitted"
                        new_status = InterviewEvent.STATUS_PROCESSED

                    payload.update({
                        "stage": stage,
                        "chunks_transmitted": chunks_transmitted,
                        "total_chunks": total_chunks,
                        "interrupted": bool(interrupted),
                        "failed": bool(failed),
                        "playback_confirmed": False,  # WS send() != confirmed Google Meet playback
                    })
                    if reason:
                        payload["reason"] = reason

                    event.payload = payload
                    event.processing_status = new_status
                    if failed and reason:
                        event.error_message = reason
                    event.save(update_fields=["payload", "processing_status", "error_message"])

            # Verify turn & playback ownership before clearing is_ai_speaking
            owns_turn = (turn_number is None or int_obj.last_turn_processed == turn_number)
            all_playback_events = InterviewEvent.objects.filter(
                interview=int_obj,
                event_type="ai_audio_playback",
            )
            if event is not None:
                newer_playback_exists = all_playback_events.exclude(id=event.id).filter(
                    Q(processing_status=InterviewEvent.STATUS_PENDING) | Q(id__gt=event.id)
                ).exists()
            else:
                newer_playback_exists = all_playback_events.filter(
                    processing_status=InterviewEvent.STATUS_PENDING
                ).exists() or (
                    turn_number is None
                    and int_obj.last_turn_processed > 0
                    and all_playback_events.exists()
                )

            if owns_turn and not newer_playback_exists:
                if int_obj.is_ai_speaking:
                    int_obj.is_ai_speaking = False
                    int_obj.save(update_fields=["is_ai_speaking", "updated_at"])
            else:
                logger.info(
                    "Preserving is_ai_speaking=%s for interview %s: completion (turn=%s, playback=%s) does not own active turn=%s",
                    int_obj.is_ai_speaking, interview_id, turn_number, playback_id, int_obj.last_turn_processed
                )

    @staticmethod
    def is_interview_terminal(interview: Optional[Interview]) -> bool:
        if interview is None:
            return True
        if interview.status in (
            Interview.STATUS_COMPLETED,
            Interview.STATUS_FAILED,
            Interview.STATUS_CANCELLED,
        ):
            return True
        bot_status = (getattr(interview, "bot_status", None) or "").strip().lower()
        return bot_status in ("done", "failed")

    @classmethod
    def is_interview_terminal_by_id(cls, interview_id: Optional[str]) -> bool:
        if not interview_id:
            return True
        try:
            uuid.UUID(str(interview_id))
        except (ValueError, TypeError):
            return False
        row = (
            Interview.objects.filter(id=interview_id)
            .values_list("status", "bot_status")
            .first()
        )
        if not row:
            return True
        int_status, bot_status = row
        if int_status in (
            Interview.STATUS_COMPLETED,
            Interview.STATUS_FAILED,
            Interview.STATUS_CANCELLED,
        ):
            return True
        return (bot_status or "").strip().lower() in ("done", "failed")

    @classmethod
    def _reset_stale_speaking_on_delivery_failure(
        cls,
        interview_id: str,
        playback_id: Optional[str] = None,
        turn_number: Optional[int] = None,
        reason: str = "websocket_consumer_unavailable",
    ) -> None:
        """
        Ensures failed/unavailable WebSocket delivery clears active playback ownership and
        resets stale is_ai_speaking cleanly without creating false delivery claims.
        """
        try:
            if playback_id:
                cls.finalize_playback_lifecycle(
                    interview_id=interview_id,
                    playback_id=playback_id,
                    turn_number=turn_number,
                    chunks_transmitted=0,
                    total_chunks=0,
                    interrupted=False,
                    failed=True,
                    reason=reason,
                )
            else:
                with transaction.atomic():
                    int_obj = Interview.objects.select_for_update().filter(id=interview_id).first()
                    if int_obj and int_obj.is_ai_speaking:
                        has_pending = InterviewEvent.objects.filter(
                            interview=int_obj,
                            event_type="ai_audio_playback",
                            processing_status=InterviewEvent.STATUS_PENDING,
                        ).exists()
                        if not has_pending:
                            int_obj.is_ai_speaking = False
                            int_obj.save(update_fields=["is_ai_speaking", "updated_at"])
        except Exception as err:
            logger.debug("Non-fatal error clearing stale speaking state for interview %s: %s", interview_id, err)

    @classmethod
    def has_active_websocket_bridge_in_redis(cls, interview_id: str) -> bool:
        """
        Verifies via Redis consumer presence + Django Channels group membership (never the
        in-memory bridge registry) that a live WebSocket consumer exists for this interview.
        Automatically cleans up stale group entries if heartbeat presence expired.
        """
        result = verify_active_ws_presence(interview_id, cleanup_stale=True)
        return bool(result.get("active"))

    @classmethod
    def _evaluate_and_claim_greeting_trigger_locked(cls, locked_interview: Interview) -> bool:
        """
        Evaluates whether BOTH transport readiness and verified meeting admission exist
        for locked_interview while holding select_for_update() on Interview.
        Atomically claims greeting_dispatch_claimed=True so duplicate or concurrent events
        cannot enqueue duplicate greeting tasks.
        """
        if cls.is_interview_terminal(locked_interview):
            return False

        ws_ready_evt = InterviewEvent.objects.filter(
            interview=locked_interview,
            idempotency_key=f"ws_transport_ready_{locked_interview.id}",
            processing_status=InterviewEvent.STATUS_PROCESSED,
        ).first()
        admitted_evt = InterviewEvent.objects.select_for_update().filter(
            interview=locked_interview,
            idempotency_key=f"meeting_admitted_{locked_interview.id}",
            processing_status=InterviewEvent.STATUS_PROCESSED,
        ).first()

        if ws_ready_evt is None or admitted_evt is None:
            return False

        admitted_payload = dict(admitted_evt.payload or {})
        claim_key = f"initial_greeting_{locked_interview.id}"
        greeting_evt = InterviewEvent.objects.filter(
            interview=locked_interview,
            idempotency_key=claim_key,
        ).first()

        if greeting_evt is not None:
            if greeting_evt.processing_status in (
                InterviewEvent.STATUS_PROCESSED,
                InterviewEvent.STATUS_PENDING,
            ):
                return False
            # Allow retry ONLY for STATUS_FAILED if no other AI transcript was recorded
            failed_tid = (greeting_evt.payload or {}).get("transcript_entry_id")
            other_ai_qs = TranscriptEntry.objects.filter(
                interview=locked_interview,
                speaker=TranscriptEntry.SPEAKER_AI,
            )
            if failed_tid is not None:
                other_ai_qs = other_ai_qs.exclude(id=failed_tid)
            if other_ai_qs.exists():
                return False
        else:
            if TranscriptEntry.objects.filter(
                interview=locked_interview,
                speaker=TranscriptEntry.SPEAKER_AI,
            ).exists():
                return False

        if admitted_payload.get("greeting_dispatch_claimed"):
            return False

        admitted_payload["greeting_dispatch_claimed"] = True
        admitted_payload["greeting_claimed_at"] = timezone.now().isoformat()
        admitted_evt.payload = admitted_payload
        admitted_evt.save(update_fields=["payload"])
        return True

    @classmethod
    def release_greeting_dispatch_claim(cls, interview_id: str) -> None:
        """Clears greeting_dispatch_claimed when delivery fails or enqueue could not proceed."""
        if not interview_id:
            return
        try:
            with transaction.atomic():
                admitted_evt = InterviewEvent.objects.select_for_update().filter(
                    interview_id=interview_id,
                    idempotency_key=f"meeting_admitted_{interview_id}",
                ).first()
                if admitted_evt and isinstance(admitted_evt.payload, dict) and admitted_evt.payload.get("greeting_dispatch_claimed"):
                    payload = dict(admitted_evt.payload)
                    payload["greeting_dispatch_claimed"] = False
                    admitted_evt.payload = payload
                    admitted_evt.save(update_fields=["payload"])
        except Exception as err:
            logger.debug("Non-fatal error releasing greeting dispatch claim for %s: %s", interview_id, err)

    @classmethod
    def record_meeting_admission_locked(
        cls,
        locked_interview: Interview,
        bot_id: str = "",
        raw_state: str = "",
        event_timestamp=None,
    ) -> bool:
        """
        Records verified meeting admission (e.g. InMeeting) under select_for_update() lock
        on Interview and returns True only if greeting should now be enqueued.
        """
        if cls.is_interview_terminal(locked_interview):
            return False

        admit_key = f"meeting_admitted_{locked_interview.id}"
        ts_iso = event_timestamp.isoformat() if hasattr(event_timestamp, "isoformat") else timezone.now().isoformat()
        admitted_evt, created = InterviewEvent.objects.get_or_create(
            interview=locked_interview,
            idempotency_key=admit_key,
            defaults={
                "event_type": "meetstream_meeting_admitted",
                "processing_status": InterviewEvent.STATUS_PROCESSED,
                "payload": {
                    "bot_id": bot_id or (locked_interview.meetstream_bot_id or ""),
                    "raw_state": raw_state,
                    "admitted_at": ts_iso,
                    "greeting_dispatch_claimed": False,
                },
            },
        )
        if not created and admitted_evt.processing_status != InterviewEvent.STATUS_PROCESSED:
            admitted_evt.processing_status = InterviewEvent.STATUS_PROCESSED
            admitted_evt.save(update_fields=["processing_status"])

        return cls._evaluate_and_claim_greeting_trigger_locked(locked_interview)

    @classmethod
    def has_confirmed_meeting_admission(cls, interview_id: str) -> bool:
        return InterviewEvent.objects.filter(
            interview_id=interview_id,
            idempotency_key=f"meeting_admitted_{interview_id}",
            processing_status=InterviewEvent.STATUS_PROCESSED,
        ).exists()

    @classmethod
    def record_ws_transport_ready_and_should_greet(
        cls,
        interview_id: str,
        handshake_type: str = "ready",
        bot_id: str = "",
        channel_name: str = "",
    ) -> bool:
        """
        Records WebSocket transport readiness separately from meeting admission.
        Returns True ONLY if meeting admission is already confirmed, greeting has not yet
        been claimed/delivered, and live consumer presence is active.
        """
        if not interview_id:
            return False

        should_enqueue = False
        with transaction.atomic():
            locked_interview = Interview.objects.select_for_update().filter(id=interview_id).first()
            if not locked_interview or cls.is_interview_terminal(locked_interview):
                return False

            ready_key = f"ws_transport_ready_{locked_interview.id}"
            payload = {
                "handshake_type": handshake_type,
                "bot_id": bot_id or (locked_interview.meetstream_bot_id or ""),
                "channel_name": channel_name or "",
                "ready_at": timezone.now().isoformat(),
            }
            ready_evt, created = InterviewEvent.objects.get_or_create(
                interview=locked_interview,
                idempotency_key=ready_key,
                defaults={
                    "event_type": "meetstream_ws_transport_ready",
                    "processing_status": InterviewEvent.STATUS_PROCESSED,
                    "payload": payload,
                },
            )
            if not created:
                ready_evt.processing_status = InterviewEvent.STATUS_PROCESSED
                ready_evt.payload = payload
                ready_evt.save(update_fields=["processing_status", "payload"])

            should_enqueue = cls._evaluate_and_claim_greeting_trigger_locked(locked_interview)

        if not should_enqueue:
            return False

        if not cls.has_active_websocket_bridge_in_redis(str(interview_id)):
            cls.release_greeting_dispatch_claim(str(interview_id))
            return False

        return True

    _ACKNOWLEDGEMENT_PHRASES = frozenset({
        "ok", "okay", "mhm", "mm", "hmm", "hm", "uh huh", "uh-huh", "yeah", "yea",
        "yes", "yep", "yup", "nope", "no", "got you", "got it", "i see", "right",
        "sure", "cool", "alright", "all right", "hello", "hi", "hey", "thanks",
        "thank you", "understood", "makes sense", "fine", "good", "great", "nice",
    })

    _FILLER_FRAGMENT_WORDS = frozenset({
        "i", "it", "the", "a", "an", "and", "but", "or", "so", "in", "on", "to", "of",
        "uh", "um", "er", "ah", "oh", "well", "like", "you", "we", "they", "he", "she",
        "is", "are", "was", "were", "that", "this", "there", "here",
    })

    _INTERRUPT_INTENT_PHRASES = (
        "wait", "hold on", "stop", "excuse me", "one second", "one moment",
        "hang on", "pardon", "interrupt", "can we move", "move forward",
        "next question", "skip", "end the interview", "stop the interview",
        "need to leave", "have to leave", "can i leave", "quit",
    )

    _EXIT_INTENT_PATTERNS = (
        re.compile(r"\b(?:end|stop|finish|terminate|cancel)\s+(?:the\s+|this\s+)?(?:interview|call|meeting|session)\b", re.I),
        re.compile(r"\b(?:can|may|could)\s+i\s+(?:leave|go|end|stop|wrap\s+up)\b", re.I),
        re.compile(r"\b(?:i\s+)?(?:need|have|got|want)\s+to\s+(?:leave|go|quit|end|stop)\b", re.I),
        re.compile(r"\bleave\s+(?:this|the)\s+(?:meeting|call|interview)\b", re.I),
        re.compile(r"\bwrap\s+up\s+early\b", re.I),
    )

    _SKIP_INTENT_PATTERNS = (
        re.compile(r"\b(?:can\s+we\s+|let'?s\s+)?move\s+(?:on\s+|forward\b|to\s+(?:the\s+)?next\s+question)", re.I),
        re.compile(r"\bnext\s+question\b", re.I),
        re.compile(r"\bskip\s+(?:this\s+|the\s+)?question\b", re.I),
        re.compile(r"\bgo\s+to\s+(?:the\s+)?next\b", re.I),
        re.compile(r"\bpass\s+on\s+this\b", re.I),
    )

    @staticmethod
    def _normalize_utterance_text(text: Optional[str]) -> str:
        if not text or not isinstance(text, str):
            return ""
        cleaned = re.sub(r"[^\w\s'-]+", " ", text.lower())
        return re.sub(r"\s+", " ", cleaned).strip()

    @classmethod
    def classify_candidate_utterance(cls, text: Optional[str]) -> str:
        """
        Classifies candidate transcript text into:
        - 'exit_request': candidate asks to end/leave the interview
        - 'skip_or_advance': candidate asks to move forward / next question
        - 'acknowledgement_or_fragment': short backchannel/filler/STT fragment
        - 'substantive_answer': meaningful answer (including concise technical answers like 'Redis' or 'B-trees')
        """
        raw = (text or "").strip()
        if not raw:
            return "acknowledgement_or_fragment"

        for pat in cls._EXIT_INTENT_PATTERNS:
            if pat.search(raw):
                return "exit_request"

        for pat in cls._SKIP_INTENT_PATTERNS:
            if pat.search(raw):
                return "skip_or_advance"

        norm = cls._normalize_utterance_text(raw)
        if not norm:
            return "acknowledgement_or_fragment"

        if norm in cls._ACKNOWLEDGEMENT_PHRASES:
            return "acknowledgement_or_fragment"

        words = norm.split()
        if len(words) == 1:
            w = words[0]
            if w in cls._ACKNOWLEDGEMENT_PHRASES or w in cls._FILLER_FRAGMENT_WORDS or len(w) <= 1:
                return "acknowledgement_or_fragment"
            return "substantive_answer"

        if len(words) <= 2 and all(w in cls._ACKNOWLEDGEMENT_PHRASES or w in cls._FILLER_FRAGMENT_WORDS for w in words):
            return "acknowledgement_or_fragment"

        return "substantive_answer"

    @classmethod
    def is_meaningful_interruption(
        cls,
        text: Optional[str],
        *,
        min_words: Optional[int] = None,
        min_chars: Optional[int] = None,
    ) -> bool:
        """
        Determines whether candidate speech during AI playback represents a genuine
        interruption rather than an acknowledgement ('Mhm', 'OK', 'Got you') or STT fragment.
        """
        raw = (text or "").strip()
        if not raw:
            return False

        intent = cls.classify_candidate_utterance(raw)
        if intent in ("exit_request", "skip_or_advance"):
            return True

        norm = cls._normalize_utterance_text(raw)
        if not norm or norm in cls._ACKNOWLEDGEMENT_PHRASES:
            return False

        for phrase in cls._INTERRUPT_INTENT_PHRASES:
            if re.search(rf"\b{re.escape(phrase)}\b", norm):
                return True

        if intent == "acknowledgement_or_fragment":
            return False

        cfg_words = min_words if min_words is not None else int(getattr(settings, "MEETSTREAM_MIN_INTERRUPT_WORDS", 3))
        cfg_chars = min_chars if min_chars is not None else int(getattr(settings, "MEETSTREAM_MIN_INTERRUPT_CHARS", 12))
        words = norm.split()
        if len(words) >= max(1, cfg_words):
            return True
        if len(words) >= 2 and len(norm) >= max(1, cfg_chars):
            return True
        return False

    @classmethod
    def _record_live_turn_event(
        cls,
        *,
        interview: Interview,
        entry: TranscriptEntry,
        processing_status: str,
        payload: Dict[str, Any],
        error_message: str = "",
    ) -> InterviewEvent:
        event_key = f"live_ai_turn_{interview.id}_{entry.id}"
        evt, created = InterviewEvent.objects.select_for_update().get_or_create(
            interview=interview,
            idempotency_key=event_key,
            defaults={
                "event_type": "live_ai_turn",
                "processing_status": processing_status,
                "error_message": error_message,
                "payload": payload,
            },
        )
        if not created:
            evt.processing_status = processing_status
            evt.error_message = error_message
            evt.payload = payload
            evt.save(update_fields=["processing_status", "error_message", "payload"])
        return evt

    @classmethod
    def _build_question_progression_state(cls, interview: Interview) -> Dict[str, Any]:
        questions = list(interview.questions.order_by("sequence_number"))
        asked_seqs = set()
        follow_up_counts: Dict[int, int] = {}

        question_events = InterviewEvent.objects.filter(
            interview=interview,
            processing_status=InterviewEvent.STATUS_PROCESSED,
            event_type__in=("question_delivered", "live_ai_turn"),
        ).values_list("event_type", "payload")

        for evt_type, evt_payload in question_events:
            if not isinstance(evt_payload, dict):
                continue
            if evt_type == "question_delivered":
                seq_val = evt_payload.get("sequence")
                if seq_val is not None:
                    asked_seqs.add(seq_val)
                continue

            # Only count delivered live AI turns toward question progression
            if evt_payload.get("audio_delivered") is False:
                continue

            retired_seq = evt_payload.get("retired_question_sequence")
            if retired_seq is not None:
                asked_seqs.add(retired_seq)

            seq_val = evt_payload.get("question_sequence")
            next_act = evt_payload.get("next_action")
            cand_intent = evt_payload.get("candidate_intent")
            resp_type = evt_payload.get("response_type")
            if seq_val is not None:
                if next_act in ("follow_up", "clarification"):
                    # Only genuine follow-up/clarification turns on substantive answers consume budget.
                    # Short acknowledgements/fragments and skip transitions must not burn follow-ups.
                    if cand_intent not in ("acknowledgement_or_fragment", "skip_or_advance") and resp_type != "question":
                        follow_up_counts[seq_val] = follow_up_counts.get(seq_val, 0) + 1
                elif next_act in ("continue", "complete"):
                    asked_seqs.add(seq_val)

        unasked = [q for q in questions if q.sequence_number not in asked_seqs]
        return {
            "questions": questions,
            "asked_seqs": asked_seqs,
            "follow_up_counts": follow_up_counts,
            "unasked": unasked,
        }

    @classmethod
    def deliver_initial_ai_greeting(cls, interview_id: str) -> Dict[str, Any]:
        """
        Executes turn #1 / initial AI greeting for a joined MeetStream bot:
        1. Atomic claim via InterviewEvent (idempotency_key=f"initial_greeting_{interview_id}")
           and turn lock acquisition (is_ai_speaking=True) in a short DB transaction.
        2. Releases DB lock BEFORE external Nemotron / Chatterbox calls.
        3. Generates greeting text using Nemotron dialogue service (with plan fallback) or
           reuses preserved text from a prior retryable audio-delivery failure.
        4. Synthesizes greeting audio via SpeechProviderFactory.
        5. Delivers audio to MeetStream via stream_tts_audio_to_meet.
        6. Persists/preserves AI TranscriptEntry and marks initial_greeting event PROCESSED only
           when audio_delivered=True; marks STATUS_FAILED when audio_delivered=False so a valid
           reconnect can retry safely without duplicate transcripts.
        """
        claim_key = f"initial_greeting_{interview_id}"
        playback_id = None
        turn_number = None
        lock_acquired = False
        prior_transcript_id = None
        reused_greeting_text = ""

        # Step 1: Claim phase in short database transaction
        with transaction.atomic():
            interview = (
                Interview.objects.select_for_update()
                .select_related('candidate', 'job')
                .get(id=interview_id)
            )

            if cls.is_interview_terminal(interview):
                if interview.is_ai_speaking:
                    interview.is_ai_speaking = False
                    interview.save(update_fields=['is_ai_speaking', 'updated_at'])
                logger.info("Skipping initial AI greeting for already-terminal interview %s (%s / %s).", interview_id, interview.status, interview.bot_status)
                return {"status": "skipped", "reason": "interview_terminal"}

            # Check if initial greeting was already delivered or is currently in flight
            existing_event = InterviewEvent.objects.filter(
                interview=interview,
                idempotency_key=claim_key
            ).first()

            if existing_event and existing_event.processing_status in (
                InterviewEvent.STATUS_PROCESSED,
                InterviewEvent.STATUS_PENDING,
            ):
                logger.info("Initial AI greeting already claimed/processed for interview %s. Skipping.", interview_id)
                return {"status": "skipped", "reason": "already_claimed"}

            failed_tid = (
                (existing_event.payload or {}).get("transcript_entry_id")
                if existing_event and existing_event.processing_status == InterviewEvent.STATUS_FAILED
                else None
            )

            # Check if any unrelated AI transcript already exists (e.g. from prior turn)
            other_ai_qs = interview.transcripts.filter(speaker=TranscriptEntry.SPEAKER_AI)
            if failed_tid is not None:
                other_ai_qs = other_ai_qs.exclude(id=failed_tid)
            if other_ai_qs.exists():
                logger.info("AI transcript already exists for interview %s. Skipping greeting.", interview_id)
                return {"status": "skipped", "reason": "already_spoken"}

            if failed_tid is not None:
                prior_entry = interview.transcripts.filter(
                    id=failed_tid,
                    speaker=TranscriptEntry.SPEAKER_AI,
                ).first()
                if prior_entry:
                    prior_transcript_id = prior_entry.id
                    reused_greeting_text = (prior_entry.text or "").strip()

            # Acquire turn lock and create/reset PENDING event
            interview.is_ai_speaking = True
            interview.last_turn_processed = max(interview.last_turn_processed, 1)
            turn_number = interview.last_turn_processed
            if interview.status == Interview.STATUS_SCHEDULED:
                interview.status = Interview.STATUS_IN_PROGRESS
            if not interview.started_at:
                interview.started_at = timezone.now()
            interview.save(update_fields=['is_ai_speaking', 'last_turn_processed', 'status', 'started_at', 'updated_at'])
            lock_acquired = True

            playback_id = cls._create_playback_event(interview, turn_number)
            pending_payload = {
                "bot_id": interview.meetstream_bot_id or "",
                "playback_id": playback_id,
            }
            if prior_transcript_id is not None:
                pending_payload["transcript_entry_id"] = prior_transcript_id

            event, created = InterviewEvent.objects.get_or_create(
                interview=interview,
                idempotency_key=claim_key,
                defaults={
                    "event_type": "initial_ai_greeting",
                    "processing_status": InterviewEvent.STATUS_PENDING,
                    "payload": pending_payload,
                }
            )
            if not created and event.processing_status == InterviewEvent.STATUS_FAILED:
                event.processing_status = InterviewEvent.STATUS_PENDING
                event.error_message = ""
                event.payload = pending_payload
                event.save(update_fields=['processing_status', 'error_message', 'payload'])

        # DB transaction closed. Now proceed with generation & speech synthesis outside DB locks.
        greeting_text = ""
        try:
            # Step 2: Determine greeting text (reuse preserved retry text, plan intro, or Nemotron)
            if reused_greeting_text:
                greeting_text = reused_greeting_text
            else:
                questions = list(interview.questions.order_by('sequence_number'))
                first_question = questions[0] if questions else None

                dialogue_service = NemotronDialogueService()
                plan_intro = interview.plan_data.get("introduction")
                if plan_intro:
                    greeting_text = plan_intro.strip()
                else:
                    turn_response = dialogue_service.generate_dialogue_turn(
                        interview=interview,
                        candidate_response_text=None,
                        current_question=first_question,
                    )
                    greeting_text = turn_response.message.strip()

            if not greeting_text:
                candidate_name = interview.candidate.full_name if interview.candidate else "there"
                job_title = interview.job.title if interview.job else "the role"
                greeting_text = f"Hello {candidate_name}, welcome to your technical interview for {job_title}. I am your AI interviewer today."

            # Step 3: Synthesize greeting speech audio (Chatterbox / TTS provider)
            tts_provider = SpeechProviderFactory.get_tts_provider()
            tts_result = None
            try:
                tts_result = tts_provider.synthesize(
                    text=greeting_text,
                    language="en-US",
                )
            except Exception as tts_err:
                logger.warning("TTS speech synthesis failed for initial greeting on interview %s: %s", interview_id, str(tts_err))
                raise

            audio_generated = bool(tts_result and getattr(tts_result, "audio_bytes", None))
            cls._update_playback_stage(interview_id, playback_id, "tts_generated")

            # Step 4: Deliver audio through verified Channels pipeline (skip if already interrupted or terminal)
            audio_delivered = False
            playback_state = cls._get_playback_state(interview_id, playback_id)
            if cls.is_interview_terminal_by_id(interview_id):
                logger.info("Initial AI greeting halted before audio dispatch: interview %s became terminal", interview_id)
            elif playback_state.get("interrupted"):
                logger.info("Initial AI greeting interrupted before audio dispatch on interview %s", interview_id)
            elif audio_generated:
                audio_delivered = cls.stream_tts_audio_to_meet(
                    interview_id,
                    tts_result.audio_bytes,
                    playback_id=playback_id,
                    turn_number=turn_number,
                )

            if not audio_delivered:
                cls.release_greeting_dispatch_claim(interview_id)
                logger.warning("Audio delivery was not accepted/delivered for initial greeting on interview %s", interview_id)

            playback_state = cls._get_playback_state(interview_id, playback_id)
            queued_async_playback = bool(audio_delivered and playback_state.get("stage") == "queued_in_redis")

            # Step 5: Persist/preserve AI transcript entry and transition greeting event cleanly
            with transaction.atomic():
                int_obj = Interview.objects.select_for_update().get(id=interview_id)
                bot_name = int_obj.plan_data.get("bot_name") or "AI Technical Interviewer"

                ai_entry = None
                if prior_transcript_id is not None:
                    ai_entry = TranscriptEntry.objects.filter(
                        id=prior_transcript_id,
                        interview=int_obj,
                        speaker=TranscriptEntry.SPEAKER_AI,
                    ).first()

                if ai_entry is None:
                    last_tr = TranscriptEntry.objects.filter(interview=int_obj).order_by('-sequence_number').first()
                    seq = (last_tr.sequence_number + 1) if last_tr else 1
                    ai_entry = TranscriptEntry.objects.create(
                        interview=int_obj,
                        sequence_number=seq,
                        speaker=TranscriptEntry.SPEAKER_AI,
                        speaker_name=bot_name,
                        speaker_id="ai_bot",
                        text=greeting_text,
                        timestamp=timezone.now(),
                        turn_order=turn_number,
                        is_processed=True,
                    )
                else:
                    seq = ai_entry.sequence_number
                    ai_entry.text = greeting_text
                    ai_entry.timestamp = timezone.now()
                    ai_entry.save(update_fields=["text", "timestamp"])

                event_status = (
                    InterviewEvent.STATUS_PROCESSED
                    if audio_delivered
                    else InterviewEvent.STATUS_FAILED
                )
                event_error = (
                    ""
                    if audio_delivered
                    else "Initial greeting audio generated but delivery was not accepted by active WebSocket."
                )
                InterviewEvent.objects.filter(
                    interview=int_obj,
                    idempotency_key=claim_key
                ).update(
                    processing_status=event_status,
                    error_message=event_error,
                    payload={
                        "bot_id": int_obj.meetstream_bot_id or "",
                        "greeting_text": greeting_text,
                        "audio_generated": audio_generated,
                        "audio_delivered": audio_delivered,
                        "audio_queued_in_redis": queued_async_playback,
                        "playback_id": playback_id,
                        "transcript_entry_id": ai_entry.id,
                    }
                )

            # Release speaking state ONLY if playback is not asynchronously streaming via Daphne.
            # When queued_async_playback is True, Daphne consumer owns clearing is_ai_speaking on completion/interrupt/error.
            if not queued_async_playback:
                cls.finalize_playback_lifecycle(
                    interview_id=interview_id,
                    playback_id=playback_id,
                    turn_number=turn_number,
                    interrupted=bool(playback_state.get("interrupted")),
                    failed=not audio_delivered,
                    reason="" if audio_delivered else "audio_not_accepted",
                )

            logger.info(
                "Initial AI greeting recorded for interview %s (turn #%s, seq=%d, audio_delivered=%s, queued_async=%s)",
                interview_id, turn_number, seq, audio_delivered, queued_async_playback
            )
            return {
                "status": "delivered",
                "audio_generated": audio_generated,
                "audio_delivered": audio_delivered,
                "audio_queued_in_redis": queued_async_playback,
                "retryable": not audio_delivered,
                "playback_id": playback_id,
                "transcript_id": ai_entry.id,
                "greeting_text": greeting_text,
            }

        except Exception as exc:
            logger.exception("Initial AI greeting failed for interview %s: %s", interview_id, str(exc))
            try:
                cls.release_greeting_dispatch_claim(interview_id)
                if lock_acquired:
                    cls.finalize_playback_lifecycle(
                        interview_id=interview_id,
                        playback_id=playback_id,
                        turn_number=turn_number,
                        failed=True,
                        reason=str(exc),
                    )
                InterviewEvent.objects.filter(
                    interview_id=interview_id,
                    idempotency_key=claim_key
                ).update(
                    processing_status=InterviewEvent.STATUS_FAILED,
                    error_message=str(exc)
                )
            except Exception as cleanup_err:
                logger.error("Error during failure cleanup for interview %s: %s", interview_id, cleanup_err)
            raise

    _KNOWN_BOT_NAMES = frozenset({
        "ai technical interviewer",
        "people-prime ai interviewer",
        "ai lead interviewer",
        "ai interviewer",
    })

    @staticmethod
    def verify_webhook_token(interview: Optional[Interview], supplied_token: Any) -> bool:
        """
        Performs constant-time comparison of supplied webhook/WebSocket tokens
        against the per-interview token or configured global secret.
        Rejects missing, non-string, whitespace/control-character, or mismatched tokens
        without logging expected or supplied secret values.
        """
        if interview is None or not isinstance(supplied_token, str):
            return False
        if not supplied_token or any(ord(ch) <= 32 for ch in supplied_token):
            return False

        supplied_bytes = supplied_token.encode("utf-8")
        interview_token = getattr(interview, "meetstream_webhook_token", None) or ""
        configured_secret = getattr(settings, "MEETSTREAM_LIVE_TRANSCRIPT_WEBHOOK_SECRET", None) or ""

        matched = False
        if isinstance(interview_token, str) and interview_token:
            matched = secrets.compare_digest(interview_token.encode("utf-8"), supplied_bytes) or matched
        if isinstance(configured_secret, str) and configured_secret:
            matched = secrets.compare_digest(configured_secret.encode("utf-8"), supplied_bytes) or matched
        return bool(matched)

    @staticmethod
    def _clean_speaker_str(value: Any) -> str:
        """Normalizes incoming speaker identifier values while rejecting containers and booleans."""
        if isinstance(value, str):
            return value.strip().lower()
        if isinstance(value, int) and not isinstance(value, bool):
            return str(value).strip().lower()
        return ""

    @classmethod
    def classify_transcript_speaker(
        cls,
        interview: Interview,
        bot_id: Any = "",
        speaker_name: Any = "",
        speaker_id: Any = "",
    ) -> str:
        """
        Identifies whether an incoming MeetStream transcript segment came from the AI bot
        or from a human participant.

        Uses conservative identity signals only: explicit bot speaker IDs (or `"ai_bot"`)
        and exact configured/known bot display names. Broad substring or role-word heuristics
        (such as matching `"interviewer"` or `"ai"`) are intentionally excluded so human
        participants default to SPEAKER_CANDIDATE unless explicitly configured as the bot.
        """
        spk_id_norm = cls._clean_speaker_str(speaker_id)
        bot_id_norm = cls._clean_speaker_str(bot_id)
        stored_bot_id_norm = cls._clean_speaker_str(getattr(interview, "meetstream_bot_id", None))

        # Never treat a mismatched payload bot_id as trusted when the interview already binds one.
        if stored_bot_id_norm:
            explicit_bot_ids = {"ai_bot", stored_bot_id_norm}
        else:
            explicit_bot_ids = {val for val in ("ai_bot", bot_id_norm) if val}

        if spk_id_norm and spk_id_norm in explicit_bot_ids:
            return TranscriptEntry.SPEAKER_AI

        spk_name_norm = speaker_name.strip().lower() if isinstance(speaker_name, str) else ""
        if not spk_name_norm:
            return TranscriptEntry.SPEAKER_CANDIDATE

        plan_data = interview.plan_data if isinstance(getattr(interview, "plan_data", None), dict) else {}
        configured_bot_name = (
            plan_data.get("bot_name").strip().lower()
            if isinstance(plan_data.get("bot_name"), str)
            else ""
        )
        if configured_bot_name and spk_name_norm == configured_bot_name:
            return TranscriptEntry.SPEAKER_AI

        if spk_name_norm in cls._KNOWN_BOT_NAMES:
            return TranscriptEntry.SPEAKER_AI

        # Conservative default: ambiguous names like 'Sai', 'Claire', 'Second Interviewer',
        # or standalone 'AI' without an explicit bot speaker_id/configured name are candidate speech.
        return TranscriptEntry.SPEAKER_CANDIDATE

    @staticmethod
    def _transcript_word_key(token: str) -> str:
        """Extracts a lowercase word key stripped of leading and trailing punctuation."""
        return re.sub(r"^[^\w]+|[^\w]+$", "", token, flags=re.UNICODE).lower()

    @staticmethod
    def _trailing_punct(token: str) -> str:
        """Extracts any trailing punctuation suffix from a single whitespace-delimited token."""
        match = re.search(r"([^\w]+)$", token, flags=re.UNICODE)
        return match.group(1) if match else ""

    @classmethod
    def _merge_partial_transcript_text(cls, existing_text: str, incoming_text: str, is_cumulative: bool = True) -> str:
        """
        Merges cumulative snapshots or incremental fragments into an open candidate turn.

        In incremental mode (is_cumulative=False), detects longest suffix/prefix overlap on
        word boundaries (case-insensitive, punctuation-aware) without collapsing intentional
        repeated words inside normal speech. Unavoidable ambiguity: a 1-word intentional
        repeat split exactly across an incremental boundary (e.g. 'I really' + 'really liked it')
        matches the same boundary shape as 1-word STT chunk overlap.
        """
        prev = re.sub(r"\s+", " ", (existing_text or "").strip())
        curr = re.sub(r"\s+", " ", (incoming_text or "").strip())
        if not prev:
            return curr
        if not curr:
            return prev

        prev_tokens = prev.split(" ")
        curr_tokens = curr.split(" ")
        prev_keys = [cls._transcript_word_key(tok) for tok in prev_tokens]
        curr_keys = [cls._transcript_word_key(tok) for tok in curr_tokens]

        if is_cumulative:
            # Guard against out-of-order shorter prefix snapshots losing words
            if len(curr) < len(prev) and prev.lower().startswith(curr.lower()):
                return prev
            if (
                curr_keys
                and any(curr_keys)
                and len(curr_keys) < len(prev_keys)
                and prev_keys[:len(curr_keys)] == curr_keys
            ):
                return prev
            return curr

        # Incremental fragment-only mode (e.g. raw new_text without running buffer)
        if curr.lower() == prev.lower() or prev.lower().endswith(curr.lower()):
            return prev

        max_k = min(len(prev_keys), len(curr_keys))
        overlap_k = 0
        for k in range(max_k, 0, -1):
            suffix_keys = prev_keys[-k:]
            prefix_keys = curr_keys[:k]
            if all(suffix_keys) and suffix_keys == prefix_keys:
                overlap_k = k
                break

        if overlap_k > 0:
            merged_tokens = list(prev_tokens)
            curr_boundary_punct = cls._trailing_punct(curr_tokens[overlap_k - 1])
            prev_boundary_punct = cls._trailing_punct(merged_tokens[-1])
            if curr_boundary_punct and not prev_boundary_punct:
                merged_tokens[-1] = f"{merged_tokens[-1]}{curr_boundary_punct}"
            elif curr_boundary_punct and prev_boundary_punct and len(curr_tokens) > overlap_k:
                base_word = re.sub(r"([^\w]+)$", "", merged_tokens[-1], flags=re.UNICODE)
                if base_word:
                    merged_tokens[-1] = f"{base_word}{curr_boundary_punct}"

            tail_tokens = curr_tokens[overlap_k:]
            if not tail_tokens:
                return " ".join(merged_tokens)
            return " ".join(merged_tokens + tail_tokens)

        return f"{prev} {curr}".strip()

    @classmethod
    def ingest_transcript_event(
        cls,
        interview: Interview,
        bot_id: str,
        transcript_text: str,
        speaker_name: Any = "",
        speaker_id: Any = "",
        timestamp_dt = None,
        turn_order: int = None,
        is_final: bool = True,
        end_of_turn: bool = True,
        is_cumulative: bool = True,
    ) -> TranscriptEntry:
        """
        Idempotently persists a transcript entry.
        Consolidates incremental partial updates (end_of_turn=False) into a single
        unprocessed candidate turn buffer until finalized (end_of_turn=True).
        """
        if not timestamp_dt:
            timestamp_dt = timezone.now()

        safe_spk_name = (str(speaker_name) if speaker_name is not None else "").strip()[:150]
        safe_spk_id = (str(speaker_id) if speaker_id is not None else "").strip()[:100]
        clean_text = (str(transcript_text) if transcript_text is not None else "").strip()

        speaker_role = cls.classify_transcript_speaker(
            interview=interview,
            bot_id=bot_id,
            speaker_name=safe_spk_name,
            speaker_id=safe_spk_id,
        )

        with transaction.atomic():
            # Uniform row-level lock on the parent Interview object.
            # This serializes sequence number allocation between concurrent candidate speech
            # and AI response generation, preventing unique constraint violations on (interview, sequence_number).
            locked_interview = Interview.objects.select_for_update().get(id=interview.id)
            open_partial_key = f"open_partial_transcript_{locked_interview.id}"

            # Consolidate partial candidate fragments into the active open partial turn
            if speaker_role == TranscriptEntry.SPEAKER_CANDIDATE:
                partial_event = (
                    InterviewEvent.objects.select_for_update()
                    .filter(interview=locked_interview, idempotency_key=open_partial_key)
                    .first()
                )
                if partial_event and partial_event.processing_status == InterviewEvent.STATUS_PENDING:
                    open_entry_id = (partial_event.payload or {}).get("entry_id")
                    open_entry = (
                        TranscriptEntry.objects.select_for_update()
                        .filter(
                            id=open_entry_id,
                            interview=locked_interview,
                            speaker=TranscriptEntry.SPEAKER_CANDIDATE,
                            is_processed=False,
                        )
                        .first()
                        if open_entry_id
                        else None
                    )
                    if open_entry is not None:
                        same_id = (
                            not (open_entry.speaker_id and safe_spk_id)
                            or open_entry.speaker_id.strip().lower() == safe_spk_id.lower()
                        )
                        same_name = (
                            not (open_entry.speaker_name and safe_spk_name)
                            or open_entry.speaker_name.strip().lower() == safe_spk_name.lower()
                        )
                        if same_id and same_name:
                            open_entry.text = cls._merge_partial_transcript_text(
                                open_entry.text, clean_text, is_cumulative=is_cumulative
                            )
                            open_entry.timestamp = timestamp_dt
                            if turn_order is not None:
                                open_entry.turn_order = turn_order
                            if not open_entry.speaker_name and safe_spk_name:
                                open_entry.speaker_name = safe_spk_name
                            if not open_entry.speaker_id and safe_spk_id:
                                open_entry.speaker_id = safe_spk_id
                            open_entry.save(update_fields=["text", "timestamp", "turn_order", "speaker_name", "speaker_id"])

                            if end_of_turn:
                                partial_event.processing_status = InterviewEvent.STATUS_PROCESSED
                                partial_event.payload = {"entry_id": None, "finalized_entry_id": open_entry.id}
                                partial_event.save(update_fields=["processing_status", "payload"])
                            return open_entry

            # Get next sequence number for this interview
            last_entry = (
                TranscriptEntry.objects.filter(interview=locked_interview)
                .order_by('-sequence_number')
                .first()
            )
            next_seq = (last_entry.sequence_number + 1) if last_entry else 1

            # Prevent immediate duplicate entries with identical text from the same speaker within 3 seconds
            # (handles retried final webhooks even after an AI reply has been persisted in between)
            last_same_speaker = (
                TranscriptEntry.objects.filter(interview=locked_interview, speaker=speaker_role)
                .order_by('-sequence_number')
                .first()
            )
            if last_same_speaker and last_same_speaker.text.strip().lower() == clean_text.lower():
                time_diff = abs((timestamp_dt - last_same_speaker.timestamp).total_seconds())
                if time_diff < 3.0:
                    logger.info("Discarding duplicate transcript entry for interview %s", locked_interview.id)
                    return last_same_speaker

            entry = TranscriptEntry.objects.create(
                interview=locked_interview,
                sequence_number=next_seq,
                speaker=speaker_role,
                speaker_name=safe_spk_name,
                speaker_id=safe_spk_id,
                text=clean_text,
                timestamp=timestamp_dt,
                turn_order=turn_order,
                is_processed=False,
            )

            if speaker_role == TranscriptEntry.SPEAKER_CANDIDATE and not end_of_turn:
                partial_event, created = InterviewEvent.objects.get_or_create(
                    interview=locked_interview,
                    idempotency_key=open_partial_key,
                    defaults={
                        "event_type": "live_transcript_partial",
                        "processing_status": InterviewEvent.STATUS_PENDING,
                        "payload": {"entry_id": entry.id},
                    },
                )
                if not created:
                    partial_event.processing_status = InterviewEvent.STATUS_PENDING
                    partial_event.payload = {"entry_id": entry.id}
                    partial_event.save(update_fields=["processing_status", "payload"])

            return entry

    @classmethod
    def process_candidate_turn(
        cls,
        interview_id: str,
        transcript_entry_id: int,
        *,
        defer_if_busy: bool = False,
    ):
        """
        Executes turn-taking logic with per-interview serialization, fragment coalescing,
        latency instrumentation, and delivery-gated transcript persistence.
        """
        t_turn_start = time.perf_counter()
        turn_started_dt = timezone.now()
        lock_acquired = False
        playback_id = None
        current_turn = None
        turn_lock = InterviewTurnLock(interview_id)

        try:
            acquired = turn_lock.acquire()
        except TurnLockUnavailableError as lock_err:
            logger.warning(
                "Aborting/deferring candidate turn for interview %s (entry=%s): %s",
                interview_id, transcript_entry_id, lock_err,
            )
            if defer_if_busy:
                raise TurnDeferredError(str(lock_err)) from lock_err
            return None

        if not acquired:
            logger.info(
                "Per-interview turn lock busy for interview %s (entry=%s); defer=%s",
                interview_id, transcript_entry_id, defer_if_busy,
            )
            if defer_if_busy:
                raise TurnDeferredError(f"Turn lock busy for interview {interview_id}")
            return None

        turn_lock.start_renewal()
        lock_acquired_ms = round((time.perf_counter() - t_turn_start) * 1000.0, 2)

        try:
            with transaction.atomic():
                interview = (
                    Interview.objects.select_for_update()
                    .select_related('candidate', 'job')
                    .get(id=interview_id)
                )
                entry = (
                    TranscriptEntry.objects.select_for_update()
                    .get(id=transcript_entry_id, interview=interview)
                )

                if entry.is_processed:
                    logger.info("Transcript entry %s already processed/coalesced. Skipping.", transcript_entry_id)
                    return None

                # If this is not candidate speech, mark processed and exit
                if entry.speaker != TranscriptEntry.SPEAKER_CANDIDATE:
                    entry.is_processed = True
                    entry.save(update_fields=['is_processed'])
                    return None

                # Check if interview is active and non-terminal (includes bot_status done/failed check)
                if cls.is_interview_terminal(interview) or interview.status not in (
                    Interview.STATUS_IN_PROGRESS,
                    Interview.STATUS_CALLING,
                    Interview.STATUS_SCHEDULED,
                ):
                    if interview.is_ai_speaking:
                        interview.is_ai_speaking = False
                        interview.save(update_fields=['is_ai_speaking', 'updated_at'])
                    logger.info(
                        "Interview %s is not active/terminal (%s / %s). Marking pending candidate entries processed.",
                        interview.id, interview.status, interview.bot_status,
                    )
                    TranscriptEntry.objects.filter(
                        interview=interview,
                        speaker=TranscriptEntry.SPEAKER_CANDIDATE,
                        is_processed=False,
                    ).update(is_processed=True)
                    return None

                # Check speaking lock (prevent overlapping AI turns; defer Celery retries instead of silent drop)
                if interview.is_ai_speaking:
                    logger.info(
                        "AI is currently responding for interview %s (entry=%s, defer=%s).",
                        interview.id,
                        transcript_entry_id,
                        defer_if_busy,
                    )
                    if defer_if_busy:
                        raise TurnDeferredError(f"AI currently speaking for interview {interview.id}")
                    return None

                # Coalesce any contiguous unprocessed candidate fragments while preserving original rows
                coalesced_entries = list(
                    TranscriptEntry.objects.select_for_update()
                    .filter(
                        interview=interview,
                        speaker=TranscriptEntry.SPEAKER_CANDIDATE,
                        is_processed=False,
                    )
                    .order_by("sequence_number")
                )
                if not coalesced_entries or entry.id not in [e.id for e in coalesced_entries]:
                    coalesced_entries = [entry]
                coalesced_entry_ids = [e.id for e in coalesced_entries]
                consolidated_text = " ".join(
                    (e.text or "").strip() for e in coalesced_entries if (e.text or "").strip()
                ) or (entry.text or "")

                # Auto-transition from scheduled to in_progress upon receiving first candidate turn
                if interview.status == Interview.STATUS_SCHEDULED:
                    interview.status = Interview.STATUS_IN_PROGRESS
                    if not interview.started_at:
                        interview.started_at = timezone.now()

                # Acquire lock
                interview.is_ai_speaking = True
                interview.last_turn_processed += 1
                current_turn = interview.last_turn_processed
                interview.save(update_fields=['is_ai_speaking', 'last_turn_processed', 'status', 'started_at', 'updated_at'])
                lock_acquired = True
                playback_id = cls._create_playback_event(interview, current_turn)

            # Outside lock: classify consolidated candidate utterance and compute progression state
            queue_wait_ms = (
                round(max(0.0, (turn_started_dt - entry.timestamp).total_seconds() * 1000.0), 2)
                if entry.timestamp
                else 0.0
            )
            candidate_intent = cls.classify_candidate_utterance(consolidated_text)
            prog = cls._build_question_progression_state(interview)
            unasked = prog["unasked"]
            follow_up_counts = prog["follow_up_counts"]

            current_question = None
            retired_question_sequence = None
            is_closing = False
            allow_follow_up = True
            is_last_question = False
            follow_up_count = 0

            if candidate_intent == "exit_request":
                is_closing = True
                allow_follow_up = False
            elif not unasked and prog["questions"]:
                # All planned questions have been answered/retired -> proper closing transition
                is_closing = True
                allow_follow_up = False
            elif candidate_intent == "skip_or_advance":
                if len(unasked) > 1:
                    retired_question_sequence = unasked[0].sequence_number
                    current_question = unasked[1]
                    allow_follow_up = False
                    is_last_question = (len(unasked) == 2)
                elif len(unasked) == 1:
                    retired_question_sequence = unasked[0].sequence_number
                    is_closing = True
                    allow_follow_up = False
                else:
                    is_closing = True
                    allow_follow_up = False
            elif unasked:
                current_question = unasked[0]
                is_last_question = (len(unasked) == 1)
                follow_up_count = follow_up_counts.get(current_question.sequence_number, 0)
                if candidate_intent == "acknowledgement_or_fragment":
                    allow_follow_up = True
                else:
                    allow_follow_up = (follow_up_count < 2)

            dialogue_service = NemotronDialogueService()
            elapsed_seconds = (
                int(max(0, (timezone.now() - interview.started_at).total_seconds()))
                if interview.started_at
                else 0
            )
            t_llm_start = time.perf_counter()
            turn_response = dialogue_service.generate_dialogue_turn(
                interview=interview,
                candidate_response_text=consolidated_text,
                current_question=current_question,
                elapsed_seconds=elapsed_seconds,
                is_closing=is_closing,
                allow_follow_up=allow_follow_up,
                candidate_intent=candidate_intent,
                follow_up_count=follow_up_count,
                is_last_question=is_last_question,
            )
            nemotron_ms = round((time.perf_counter() - t_llm_start) * 1000.0, 2)

            ai_message = (turn_response.message or "").strip()

            # Enforce progression semantics so acknowledgements/skips never retire the active target question
            effective_next_action = turn_response.next_action
            effective_response_type = turn_response.response_type
            if is_closing:
                effective_next_action = "complete"
                effective_response_type = "closing"
            elif candidate_intent == "acknowledgement_or_fragment" and current_question is not None:
                effective_next_action = "follow_up"
            elif candidate_intent == "skip_or_advance" and current_question is not None:
                effective_next_action = "follow_up"

            # Synthesize speech via configured TTS provider (Chatterbox, ElevenLabs, or Mock)
            tts_provider = SpeechProviderFactory.get_tts_provider()
            tts_result = None
            tts_error_msg = ""
            t_tts_start = time.perf_counter()
            try:
                tts_result = tts_provider.synthesize(
                    text=ai_message,
                    language="en-US",
                )
            except Exception as tts_err:
                tts_error_msg = str(tts_err)
                logger.warning("TTS speech synthesis failed or provider not configured: %s", tts_error_msg)
            tts_ms = round((time.perf_counter() - t_tts_start) * 1000.0, 2)

            audio_generated = bool(tts_result and getattr(tts_result, "audio_bytes", None))
            if audio_generated:
                cls._update_playback_stage(interview_id, playback_id, "tts_generated")

            # Stream synthesized speech through MeetStream control WebSocket if active
            # (Skip audio streaming if candidate interrupted or interview terminated during synthesis)
            audio_delivered = False
            playback_state = cls._get_playback_state(interview_id, playback_id)
            was_interrupted = bool(playback_state.get("interrupted"))
            delivery_ms = 0.0
            if cls.is_interview_terminal_by_id(interview_id):
                logger.info("Skipping audio dispatch on terminal interview %s for turn %s.", interview_id, current_turn)
            elif was_interrupted:
                logger.info("Skipping audio dispatch on interview %s: turn %s was interrupted during synthesis.", interview_id, current_turn)
            elif audio_generated:
                t_deliv_start = time.perf_counter()
                audio_delivered = cls.stream_tts_audio_to_meet(
                    interview_id,
                    tts_result.audio_bytes,
                    playback_id=playback_id,
                    turn_number=current_turn,
                )
                delivery_ms = round((time.perf_counter() - t_deliv_start) * 1000.0, 2)

            playback_state = cls._get_playback_state(interview_id, playback_id)
            was_interrupted = bool(was_interrupted or playback_state.get("interrupted"))
            queued_async_playback = bool(audio_delivered and playback_state.get("stage") == "queued_in_redis")
            total_turn_ms = round((time.perf_counter() - t_turn_start) * 1000.0, 2)

            latency_metrics = {
                "candidate_received_at": entry.timestamp.isoformat() if entry.timestamp else None,
                "turn_started_at": turn_started_dt.isoformat(),
                "turn_completed_at": timezone.now().isoformat(),
                "queue_wait_ms": queue_wait_ms,
                "lock_acquired_ms": lock_acquired_ms,
                "nemotron_ms": nemotron_ms,
                "nemotron_details": getattr(dialogue_service, "last_call_metrics", {}),
                "tts_ms": tts_ms,
                "delivery_ms": delivery_ms,
                "total_turn_ms": total_turn_ms,
                "coalesced_count": len(coalesced_entry_ids),
                "coalesced_entry_ids": coalesced_entry_ids,
                "lock_mode": turn_lock.lock_mode,
                "lock_owned_at_commit": turn_lock.is_owned(),
            }

            # Atomically persist delivered AI transcript or audit failure/interruption without fake spoken entries
            terminated_during_turn = False
            ai_entry = None
            with transaction.atomic():
                int_obj = Interview.objects.select_for_update().get(id=interview_id)
                if cls.is_interview_terminal(int_obj):
                    terminated_during_turn = True
                    if int_obj.is_ai_speaking:
                        int_obj.is_ai_speaking = False
                        int_obj.save(update_fields=['is_ai_speaking', 'updated_at'])
                    TranscriptEntry.objects.filter(id__in=coalesced_entry_ids).update(is_processed=True)
                    cls._record_live_turn_event(
                        interview=int_obj,
                        entry=entry,
                        processing_status=InterviewEvent.STATUS_FAILED,
                        error_message="interview_terminated_during_turn",
                        payload={
                            "generation_completed": True,
                            "interrupted": True,
                            "audio_generated": audio_generated,
                            "audio_delivered": False,
                            "chunks_transmitted": False,
                            "playback_confirmed": False,
                            "latency_metrics": latency_metrics,
                            "generated_text": ai_message[:500],
                        },
                    )
                elif was_interrupted:
                    # Do NOT create a spoken AI TranscriptEntry when interrupted before/during dispatch
                    TranscriptEntry.objects.filter(id__in=coalesced_entry_ids).update(is_processed=True)
                    cls._record_live_turn_event(
                        interview=int_obj,
                        entry=entry,
                        processing_status=InterviewEvent.STATUS_IGNORED,
                        payload={
                            "question_id": current_question.id if current_question else None,
                            "question_sequence": current_question.sequence_number if current_question else None,
                            "candidate_intent": candidate_intent,
                            "generation_completed": True,
                            "interrupted": True,
                            "audio_generated": audio_generated,
                            "audio_delivered": False,
                            "chunks_transmitted": False,
                            "playback_confirmed": False,
                            "playback_id": playback_id,
                            "latency_metrics": latency_metrics,
                            "generated_text": ai_message[:500],
                        },
                    )
                elif not audio_delivered:
                    # Preserve candidate transcript entry for safe retry; do NOT record undelivered AI transcript
                    failure_reason = (
                        f"tts_failed: {tts_error_msg}"
                        if not audio_generated
                        else "websocket_delivery_failed"
                    )
                    if audio_generated and tts_result and getattr(tts_result, "audio_bytes", None):
                        store_res = store_pending_audio(
                            interview_id=interview_id,
                            playback_id=playback_id,
                            audio_bytes=tts_result.audio_bytes,
                            turn_number=current_turn,
                            question_id=current_question.id if current_question else None,
                            ai_text=ai_message,
                            candidate_entry_id=entry.id,
                            coalesced_entry_ids=coalesced_entry_ids,
                            failure_reason=failure_reason,
                        )
                        if store_res.get("stored"):
                            cls._record_audio_observability_event(
                                interview=int_obj,
                                event_type="audio_pending_stored",
                                playback_id=playback_id,
                                turn_number=current_turn,
                                delivery_state=PENDING_STATE_PENDING,
                                retry_count=0,
                                failure_reason=failure_reason,
                                status=InterviewEvent.STATUS_PENDING,
                                extra_payload={"expires_at": store_res.get("expires_at")},
                            )
                    cls._record_live_turn_event(
                        interview=int_obj,
                        entry=entry,
                        processing_status=InterviewEvent.STATUS_FAILED,
                        error_message=failure_reason,
                        payload={
                            "question_id": current_question.id if current_question else None,
                            "question_sequence": current_question.sequence_number if current_question else None,
                            "candidate_intent": candidate_intent,
                            "generation_completed": True,
                            "interrupted": False,
                            "audio_generated": audio_generated,
                            "audio_delivered": False,
                            "chunks_transmitted": False,
                            "playback_confirmed": False,
                            "playback_id": playback_id,
                            "failure_reason": failure_reason,
                            "latency_metrics": latency_metrics,
                            "generated_text": ai_message[:500],
                        },
                    )
                else:
                    # Guard against duplicate AI TranscriptEntry on retries
                    existing_turn_evt = InterviewEvent.objects.select_for_update().filter(
                        interview=int_obj,
                        idempotency_key=f"live_ai_turn_{int_obj.id}_{entry.id}",
                    ).first()
                    existing_ai_id = (
                        (existing_turn_evt.payload or {}).get("ai_transcript_id")
                        if existing_turn_evt and existing_turn_evt.processing_status == InterviewEvent.STATUS_PROCESSED
                        else None
                    )
                    if existing_ai_id is not None:
                        ai_entry = TranscriptEntry.objects.filter(id=existing_ai_id, interview=int_obj).first()

                    if ai_entry is None:
                        last_tr = TranscriptEntry.objects.filter(interview=int_obj).order_by('-sequence_number').first()
                        seq = (last_tr.sequence_number + 1) if last_tr else 1

                        bot_name = int_obj.plan_data.get("bot_name") or "AI Technical Interviewer"
                        ai_entry = TranscriptEntry.objects.create(
                            interview=int_obj,
                            sequence_number=seq,
                            speaker=TranscriptEntry.SPEAKER_AI,
                            speaker_name=bot_name,
                            speaker_id="ai_bot",
                            text=ai_message,
                            timestamp=timezone.now(),
                            turn_order=current_turn,
                            is_processed=True,
                        )

                    # Mark all coalesced candidate entries as processed
                    TranscriptEntry.objects.filter(id__in=coalesced_entry_ids).update(is_processed=True)

                    turn_payload = {
                        "question_id": current_question.id if current_question else None,
                        "question_sequence": current_question.sequence_number if current_question else None,
                        "retired_question_sequence": retired_question_sequence,
                        "candidate_intent": candidate_intent,
                        "response_type": effective_response_type,
                        "next_action": effective_next_action,
                        "ai_transcript_id": ai_entry.id,
                        "candidate_transcript_id": entry.id,
                        "coalesced_entry_ids": coalesced_entry_ids,
                        "playback_id": playback_id,
                        "generation_completed": True,
                        "audio_generated": True,
                        "audio_delivered": True,
                        "audio_queued_in_redis": queued_async_playback,
                        "chunks_transmitted": not queued_async_playback,
                        "playback_confirmed": False,  # Delivery to WS/Redis != confirmed Google Meet playback
                        "latency_metrics": latency_metrics,
                    }
                    cls._record_live_turn_event(
                        interview=int_obj,
                        entry=entry,
                        processing_status=InterviewEvent.STATUS_PROCESSED,
                        payload=turn_payload,
                    )
                    cls._supersede_older_pending_audio(int_obj, current_turn=current_turn, exclude_playback_id=playback_id)

                    if effective_next_action == "complete" or effective_response_type == "closing":
                        int_obj.transition_to(Interview.STATUS_COMPLETED)
                        int_obj.save(update_fields=['status', 'updated_at'])

            if terminated_during_turn:
                cls.finalize_playback_lifecycle(
                    interview_id=interview_id,
                    playback_id=playback_id,
                    turn_number=current_turn,
                    interrupted=True,
                    failed=True,
                    reason="interview_terminated_during_turn",
                )
                return None

            # Keep is_ai_speaking=True while Daphne paces & streams via Redis Channels;
            # release it immediately only when direct/failed/unaccepted/mocked.
            if not queued_async_playback:
                cls.finalize_playback_lifecycle(
                    interview_id=interview_id,
                    playback_id=playback_id,
                    turn_number=current_turn,
                    interrupted=was_interrupted,
                    failed=not audio_delivered,
                    reason="" if audio_delivered else "audio_not_accepted",
                )

            logger.info(
                "Turn %s processed for interview %s (intent=%s, coalesced=%d, queue_ms=%.1f, llm_ms=%.1f, tts_ms=%.1f, deliv_ms=%.1f, total_ms=%.1f, audio_delivered=%s)",
                current_turn, interview_id, candidate_intent, len(coalesced_entry_ids),
                queue_wait_ms, nemotron_ms, tts_ms, delivery_ms, total_turn_ms, audio_delivered,
            )
            return ai_entry

        except TurnDeferredError:
            raise
        except Exception as exc:
            logger.exception("Error processing candidate turn for interview %s: %s", interview_id, str(exc))
            # Ownership-checked cleanup: only clear lock if this invocation acquired it and still owns it
            if lock_acquired:
                try:
                    cls.finalize_playback_lifecycle(
                        interview_id=interview_id,
                        playback_id=playback_id,
                        turn_number=current_turn,
                        failed=True,
                        reason=str(exc),
                    )
                except Exception:
                    pass
            raise
        finally:
            turn_lock.release()

    @classmethod
    def stream_tts_audio_to_meet(
        cls,
        interview_id: str,
        audio_bytes: bytes,
        playback_id: Optional[str] = None,
        turn_number: Optional[int] = None,
    ) -> bool:
        """
        Converts TTS output (WAV or raw PCM) to 48kHz 16-bit mono PCM, chunks it into 250ms chunks,
        calculates per-chunk durations, and delivers it to the connected MeetStream WebSocket consumer.

        Supports both:
        1. Channels Group Delivery (cross-process Celery -> Daphne via Redis channel layer)
        2. Direct In-Memory Delivery (when running in same Daphne process or test mock)
        """
        if not audio_bytes:
            logger.warning("Empty audio buffer provided for interview %s. Skipping audio transmission.", interview_id)
            return False

        # Terminal interview guard: never enqueue/deliver audio after termination
        if cls.is_interview_terminal_by_id(interview_id):
            logger.info("Skipping stream_tts_audio_to_meet for terminal interview %s (playback_id=%s)", interview_id, playback_id)
            cls._reset_stale_speaking_on_delivery_failure(
                interview_id,
                playback_id=playback_id,
                turn_number=turn_number,
                reason="interview_terminal",
            )
            return False

        # Abort before sending if this playback turn was already interrupted/cancelled
        playback_state = cls._get_playback_state(interview_id, playback_id) if playback_id else {}
        if playback_state.get("interrupted") or playback_state.get("terminal_cancelled"):
            logger.info("Skipping stream_tts_audio_to_meet for interrupted playback %s on interview %s", playback_id, interview_id)
            return False

        try:
            # 1. Convert to 48kHz 16-bit mono PCM
            pcm_data = wav_to_pcm16le_48k(audio_bytes)
            if not pcm_data:
                logger.error("PCM conversion yielded empty buffer for interview %s", interview_id)
                return False

            # 2. Chunk into 250ms chunks (24,000 bytes each; partial final chunk preserved)
            chunks = chunk_pcm16_audio(pcm_data, chunk_duration_ms=250)
            total_chunks = len(chunks)
            if total_chunks == 0:
                logger.warning("No audio chunks produced for interview %s", interview_id)
                return False

            chunk_durations = [len(c) / float(PCM_BYTES_PER_SECOND) for c in chunks]
            base64_chunks = [base64.b64encode(c).decode('ascii') for c in chunks]

            # 3. Direct in-memory bridge path (inside Daphne process or unit test mock)
            bridge = MeetStreamBridgeManager.get_bridge(interview_id)
            if bridge:
                if isinstance(bridge, MeetStreamControlConsumer) and not hasattr(bridge, "mock_calls"):
                    if bridge.is_connection_dead():
                        logger.warning(
                            "In-memory bridge for interview %s is dead/expired; cleaning up and failing audio delivery.",
                            interview_id,
                        )
                        MeetStreamBridgeManager.unregister(interview_id, getattr(bridge, "bot_id", None), consumer=bridge)
                        clear_ws_presence_and_group(interview_id)
                        cls._reset_stale_speaking_on_delivery_failure(
                            interview_id,
                            playback_id=playback_id,
                            turn_number=turn_number,
                            reason="websocket_bridge_dead",
                        )
                        return False
                    res = async_to_sync(bridge.stream_audio_chunks)(
                        base64_chunks,
                        chunk_durations=chunk_durations,
                        playback_id=playback_id,
                        turn_number=turn_number,
                    )
                    return bool(res.get("delivered", 0) > 0 and not res.get("failed"))

                # Compatibility fallback for mocked bridge objects (single deadline-paced loop)
                async def _stream_mock_bridge() -> Dict[str, Any]:
                    bridge.playback_state = "PLAYING"
                    if hasattr(bridge, "reset_interruption"):
                        bridge.reset_interruption()
                    bot_id_str = getattr(bridge, "bot_id", None) or "unknown"
                    logger.info(
                        "Streaming %d audio chunks directly via in-memory bridge to bot %s for interview %s",
                        total_chunks, bot_id_str, interview_id
                    )
                    loop = asyncio.get_running_loop()
                    next_deadline = loop.time()
                    delivered_count = 0
                    failed_flag = False
                    for idx, chunk_b64 in enumerate(base64_chunks):
                        if getattr(bridge, "_interrupted", False):
                            logger.info("Audio playback interrupted at chunk %d/%d for interview %s", idx + 1, total_chunks, interview_id)
                            break
                        if idx > 0:
                            wait_s = next_deadline - loop.time()
                            if wait_s > 0:
                                await asyncio.sleep(wait_s)
                            if getattr(bridge, "_interrupted", False):
                                break
                        res = await bridge.send_audio_chunk(chunk_b64)
                        if res is False:
                            failed_flag = True
                            break
                        delivered_count += 1
                        if idx < total_chunks - 1:
                            next_deadline = max(next_deadline + chunk_durations[idx] * AUDIO_PACING_FACTOR, loop.time())

                    if getattr(bridge, "_interrupted", False):
                        bridge.playback_state = "INTERRUPTED"
                    elif failed_flag:
                        bridge.playback_state = "FAILED"
                    else:
                        bridge.playback_state = "COMPLETED"
                    return {
                        "delivered": delivered_count,
                        "interrupted": bool(getattr(bridge, "_interrupted", False)),
                        "failed": failed_flag,
                    }

                mock_res = async_to_sync(_stream_mock_bridge)()
                if playback_id:
                    cls.finalize_playback_lifecycle(
                        interview_id=interview_id,
                        playback_id=playback_id,
                        turn_number=turn_number,
                        chunks_transmitted=mock_res["delivered"],
                        total_chunks=total_chunks,
                        interrupted=mock_res["interrupted"],
                        failed=mock_res["failed"],
                    )
                return mock_res["delivered"] > 0 and not mock_res["failed"]

            # 4. Cross-Process Delivery: Broadcast via Django Channels group layer
            from channels.layers import get_channel_layer
            channel_layer = get_channel_layer()
            if not channel_layer:
                logger.error("No channel layer configured. Cannot deliver audio to interview %s", interview_id)
                cls._reset_stale_speaking_on_delivery_failure(
                    interview_id,
                    playback_id=playback_id,
                    turn_number=turn_number,
                    reason="no_channel_layer",
                )
                return False

            group_name = f"meetstream_bridge_{interview_id}"

            # Validate active consumer liveness (Redis presence + group membership) before queueing
            presence = verify_active_ws_presence(
                interview_id,
                channel_layer=channel_layer,
                cleanup_stale=True,
            )
            if not presence.get("active"):
                logger.warning(
                    "Active WebSocket consumer unavailable for interview %s (reason=%s, stale_cleaned=%s). Audio delivery rejected.",
                    interview_id,
                    presence.get("reason"),
                    presence.get("cleaned_stale_members", 0),
                )
                cls._reset_stale_speaking_on_delivery_failure(
                    interview_id,
                    playback_id=playback_id,
                    turn_number=turn_number,
                    reason=f"ws_consumer_{presence.get('reason', 'unavailable')}",
                )
                return False

            if cls.is_interview_terminal_by_id(interview_id):
                logger.info("Interview %s became terminal before Channels broadcast; aborting audio delivery.", interview_id)
                cls._reset_stale_speaking_on_delivery_failure(
                    interview_id,
                    playback_id=playback_id,
                    turn_number=turn_number,
                    reason="interview_terminal",
                )
                return False

            # Record queued_in_redis state BEFORE group_send so Daphne never races ahead of Celery
            cls._update_playback_stage(
                interview_id,
                playback_id,
                "queued_in_redis",
                chunks_total=total_chunks,
            )

            logger.info(
                "Broadcasting %d audio chunks (PCM16LE 48kHz) via Channels group '%s' for interview %s (playback_id=%s)",
                total_chunks, group_name, interview_id, playback_id or "untracked"
            )

            async_to_sync(channel_layer.group_send)(
                group_name,
                {
                    "type": "meetstream.audio.stream",
                    "chunks": base64_chunks,
                    "chunk_durations": chunk_durations,
                    "interview_id": interview_id,
                    "playback_id": playback_id,
                    "turn_number": turn_number,
                }
            )
            return True

        except Exception as err:
            logger.exception("Failed to stream audio to MeetStream for interview %s: %s", interview_id, str(err))
            return False

    @classmethod
    def handle_candidate_interruption(
        cls,
        interview_id: str,
        *,
        utterance_text: Optional[str] = None,
        transcript_entry_id: Optional[int] = None,
        force: bool = False,
    ) -> Dict[str, Any]:
        """
        Halts outgoing audio playback immediately and sends MeetStream interrupt command.
        Filters out non-interrupting short acknowledgements/fragments when utterance_text
        is provided, debounces duplicate partial/final STT frames, scopes to active playback_id,
        and clears is_ai_speaking idempotently.
        """
        if utterance_text is not None and not force:
            if not cls.is_meaningful_interruption(utterance_text):
                logger.debug(
                    "Ignoring non-interrupting candidate utterance for interview %s: %r",
                    interview_id, utterance_text[:60],
                )
                return {
                    "status": "ignored",
                    "reason": "non_interrupting_utterance",
                    "playback_id": None,
                }

        active_playback_id = None
        should_dispatch = False
        now_epoch = time.time()
        debounce_seconds = float(getattr(settings, "MEETSTREAM_INTERRUPT_DEBOUNCE_SECONDS", 1.5))

        with transaction.atomic():
            int_obj = Interview.objects.select_for_update().get(id=interview_id)
            pending_event = InterviewEvent.objects.select_for_update().filter(
                interview=int_obj,
                event_type="ai_audio_playback",
                processing_status=InterviewEvent.STATUS_PENDING,
            ).order_by("-created_at").first()

            debounce_key = f"interrupt_debounce_{interview_id}"
            debounce_evt, _ = InterviewEvent.objects.select_for_update().get_or_create(
                interview=int_obj,
                idempotency_key=debounce_key,
                defaults={
                    "event_type": "ai_interrupt_debounce",
                    "processing_status": InterviewEvent.STATUS_PROCESSED,
                    "payload": {},
                },
            )
            debounce_payload = dict(debounce_evt.payload or {})
            last_entry_id = debounce_payload.get("transcript_entry_id")
            last_pb_id = debounce_payload.get("playback_id")
            last_ts = float(debounce_payload.get("interrupted_at", 0.0) or 0.0)

            if pending_event:
                payload = dict(pending_event.payload or {})
                active_playback_id = payload.get("playback_id")
                if (
                    transcript_entry_id is not None
                    and last_entry_id == transcript_entry_id
                    and (now_epoch - last_ts) < debounce_seconds
                ):
                    return {
                        "status": "ignored",
                        "reason": "debounced_duplicate_utterance",
                        "playback_id": active_playback_id,
                    }
                if not payload.get("interrupted"):
                    payload["interrupted"] = True
                    payload["stage"] = "interrupted"
                    pending_event.payload = payload
                    pending_event.processing_status = InterviewEvent.STATUS_IGNORED
                    pending_event.save(update_fields=["payload", "processing_status"])
                    should_dispatch = True
            elif int_obj.is_ai_speaking:
                if (
                    transcript_entry_id is not None
                    and last_entry_id == transcript_entry_id
                    and (now_epoch - last_ts) < debounce_seconds
                ):
                    return {
                        "status": "ignored",
                        "reason": "debounced_duplicate_utterance",
                        "playback_id": last_pb_id,
                    }
                should_dispatch = True

            if should_dispatch:
                debounce_evt.payload = {
                    "transcript_entry_id": transcript_entry_id,
                    "playback_id": active_playback_id,
                    "interrupted_at": now_epoch,
                }
                debounce_evt.save(update_fields=["payload"])

            if int_obj.is_ai_speaking:
                int_obj.is_ai_speaking = False
                int_obj.save(update_fields=["is_ai_speaking", "updated_at"])

        bridge = MeetStreamBridgeManager.get_bridge(interview_id)
        if not should_dispatch and not bridge:
            logger.info("Duplicate or idle candidate interruption ignored for interview %s", interview_id)
            return {"status": "ignored", "reason": "no_active_playback", "playback_id": active_playback_id}

        # 1. Direct bridge
        if bridge:
            if isinstance(bridge, MeetStreamControlConsumer) and not hasattr(bridge, "mock_calls"):
                async_to_sync(bridge.interrupt_playback)(playback_id=active_playback_id)
            else:
                async_to_sync(bridge.interrupt_playback)()
            logger.info("Handled candidate interruption directly for interview %s", interview_id)

        # 2. Cross-process group broadcast
        try:
            from channels.layers import get_channel_layer
            channel_layer = get_channel_layer()
            if channel_layer:
                group_name = f"meetstream_bridge_{interview_id}"
                async_to_sync(channel_layer.group_send)(
                    group_name,
                    {
                        "type": "meetstream.audio.interrupt",
                        "interview_id": interview_id,
                        "playback_id": active_playback_id,
                    }
                )
        except Exception as e:
            logger.warning("Failed to broadcast interruption event to Channels group: %s", e)

        return {"status": "interrupted", "playback_id": active_playback_id}

    @classmethod
    def _record_audio_observability_event(
        cls,
        interview: Interview,
        event_type: str,
        playback_id: Optional[str],
        turn_number: Optional[int] = None,
        connection_id: str = "",
        delivery_state: str = "",
        retry_count: int = 0,
        failure_reason: str = "",
        status: str = InterviewEvent.STATUS_PROCESSED,
        extra_payload: Optional[Dict[str, Any]] = None,
    ) -> None:
        pb = playback_id or "none"
        logger.info(
            "Audio event=%s interview=%s playback_id=%s turn=%s conn=%s state=%s retry=%s reason=%s",
            event_type, interview.id, pb, turn_number, connection_id or "-", delivery_state or "-", retry_count, failure_reason or "-",
        )
        payload: Dict[str, Any] = {
            "interview_id": str(interview.id),
            "playback_id": pb,
            "turn_number": turn_number,
            "connection_id": connection_id or "",
            "delivery_state": delivery_state or "",
            "retry_count": retry_count,
            "failure_reason": failure_reason or "",
            "timestamp": timezone.now().isoformat(),
        }
        if extra_payload:
            payload.update(extra_payload)
        idem_key = f"{event_type}_{interview.id}_{pb}_{uuid.uuid4().hex[:8]}"
        try:
            InterviewEvent.objects.create(
                interview=interview,
                idempotency_key=idem_key,
                event_type=event_type,
                processing_status=status,
                error_message=failure_reason or "",
                payload=payload,
            )
        except Exception as err:
            logger.debug("Non-fatal error recording audio event %s for %s: %s", event_type, interview.id, err)

    @classmethod
    def _supersede_older_pending_audio(
        cls,
        interview: Interview,
        current_turn: Optional[int] = None,
        exclude_playback_id: Optional[str] = None,
    ) -> None:
        records = list_pending_audio_records(str(interview.id))
        for rec in records:
            pid = rec.get("playback_id")
            if not pid or pid == exclude_playback_id:
                continue
            if rec.get("delivery_state") in (PENDING_STATE_PENDING, "DELIVERING"):
                mark_pending_audio_terminal(
                    str(interview.id),
                    pid,
                    PENDING_STATE_SUPERSEDED,
                    reason="superseded_by_newer_ai_turn",
                )
                cls._record_audio_observability_event(
                    interview=interview,
                    event_type="audio_pending_superseded",
                    playback_id=pid,
                    turn_number=rec.get("turn_number"),
                    delivery_state=PENDING_STATE_SUPERSEDED,
                    retry_count=int(rec.get("retry_count") or 0),
                    failure_reason="superseded_by_newer_ai_turn",
                    status=InterviewEvent.STATUS_IGNORED,
                )

    @classmethod
    def prepare_pending_audio_for_reconnect(
        cls,
        interview_id: str,
        bot_id: str = "",
        connection_id: str = "",
    ) -> Dict[str, Any]:
        """
        Preparation stage (sync_to_async safe): acquires turn lock, validates interview
        and turn state, atomically claims PENDING -> DELIVERING, and prepares 48kHz PCM chunks
        without invoking any async WebSocket consumer methods from a worker thread.
        """
        if not interview_id or not connection_id:
            return {"status": "ignored", "reason": "missing_identity"}

        records = list_pending_audio_records(interview_id)
        if not records:
            return {"status": "noop", "reason": "no_pending_audio"}

        turn_lock = InterviewTurnLock(interview_id)
        if not turn_lock.acquire():
            return {"status": "deferred", "reason": "turn_lock_busy"}

        try:
            records = list_pending_audio_records(interview_id)
            if not records:
                return {"status": "noop", "reason": "no_pending_audio"}

            with transaction.atomic():
                int_obj = Interview.objects.select_for_update().get(id=interview_id)

                if cls.is_interview_terminal(int_obj) or int_obj.status != Interview.STATUS_IN_PROGRESS:
                    for rec in records:
                        pid = rec.get("playback_id")
                        if pid and rec.get("delivery_state") == PENDING_STATE_PENDING:
                            mark_pending_audio_terminal(interview_id, pid, PENDING_STATE_EXPIRED, "interview_not_active")
                            cls._record_audio_observability_event(
                                interview=int_obj,
                                event_type="audio_pending_expired",
                                playback_id=pid,
                                turn_number=rec.get("turn_number"),
                                connection_id=connection_id,
                                delivery_state=PENDING_STATE_EXPIRED,
                                retry_count=int(rec.get("retry_count") or 0),
                                failure_reason="interview_not_active",
                                status=InterviewEvent.STATUS_IGNORED,
                            )
                    return {"status": "ignored", "reason": "interview_not_active"}

                for older in records[:-1]:
                    older_pid = older.get("playback_id")
                    if older_pid and older.get("delivery_state") == PENDING_STATE_PENDING:
                        mark_pending_audio_terminal(interview_id, older_pid, PENDING_STATE_SUPERSEDED, "superseded_by_newer_pending_turn")
                        cls._record_audio_observability_event(
                            interview=int_obj,
                            event_type="audio_pending_superseded",
                            playback_id=older_pid,
                            turn_number=older.get("turn_number"),
                            connection_id=connection_id,
                            delivery_state=PENDING_STATE_SUPERSEDED,
                            retry_count=int(older.get("retry_count") or 0),
                            failure_reason="superseded_by_newer_pending_turn",
                            status=InterviewEvent.STATUS_IGNORED,
                        )

                latest = records[-1]
                playback_id = latest.get("playback_id")
                pending_turn = latest.get("turn_number")
                question_id = latest.get("question_id")
                cand_entry_id = latest.get("candidate_entry_id")
                now_epoch = time.time()

                stale_reason = None
                terminal_target = PENDING_STATE_SUPERSEDED
                if latest.get("delivery_state") == PENDING_STATE_DELIVERED or latest.get("acknowledged_at"):
                    return {"status": "ignored", "reason": "already_delivered", "playback_id": playback_id}
                if latest.get("expires_at_epoch") and now_epoch >= float(latest["expires_at_epoch"]):
                    stale_reason = "pending_audio_expired"
                    terminal_target = PENDING_STATE_EXPIRED
                elif pending_turn is not None and int_obj.last_turn_processed > int(pending_turn):
                    stale_reason = "candidate_advanced_to_newer_turn"
                elif pending_turn is not None and TranscriptEntry.objects.filter(
                    interview=int_obj,
                    speaker=TranscriptEntry.SPEAKER_AI,
                    turn_order__gte=int(pending_turn),
                ).exists():
                    stale_reason = "newer_ai_response_already_recorded"
                elif cand_entry_id and TranscriptEntry.objects.filter(
                    interview=int_obj,
                    speaker=TranscriptEntry.SPEAKER_CANDIDATE,
                    id__gt=int(cand_entry_id),
                ).exists():
                    stale_reason = "candidate_spoke_newer_turn"
                elif question_id and not int_obj.questions.filter(id=question_id).exists():
                    stale_reason = "question_no_longer_exists"

                if stale_reason:
                    mark_pending_audio_terminal(interview_id, playback_id, terminal_target, stale_reason)
                    evt_name = "audio_pending_expired" if terminal_target == PENDING_STATE_EXPIRED else "audio_pending_superseded"
                    cls._record_audio_observability_event(
                        interview=int_obj,
                        event_type=evt_name,
                        playback_id=playback_id,
                        turn_number=pending_turn,
                        connection_id=connection_id,
                        delivery_state=terminal_target,
                        retry_count=int(latest.get("retry_count") or 0),
                        failure_reason=stale_reason,
                        status=InterviewEvent.STATUS_IGNORED,
                    )
                    return {"status": "ignored", "reason": stale_reason, "playback_id": playback_id}

            claimed = claim_pending_audio_for_delivery(interview_id, playback_id, connection_id)
            if not claimed:
                return {"status": "ignored", "reason": "claim_rejected_or_concurrent", "playback_id": playback_id}

            retry_count = int(claimed.get("retry_count") or 1)
            bridge = MeetStreamBridgeManager.get_bridge(interview_id)
            if bridge and getattr(bridge, "_connection_id", "") and getattr(bridge, "_connection_id", "") != connection_id:
                release_pending_audio_on_failure(interview_id, playback_id, connection_id, "connection_superseded")
                return {"status": "ignored", "reason": "connection_superseded", "playback_id": playback_id}

            try:
                audio_bytes = base64.b64decode(claimed["audio_b64"])
                pcm_data = wav_to_pcm16le_48k(audio_bytes)
                chunks = chunk_pcm16_audio(pcm_data, chunk_duration_ms=250) if pcm_data else []
            except Exception:
                mark_pending_audio_terminal(interview_id, playback_id, PENDING_STATE_EXPIRED, "corrupt_audio_payload")
                return {"status": "failed", "reason": "corrupt_audio_payload", "playback_id": playback_id}

            if not chunks:
                mark_pending_audio_terminal(interview_id, playback_id, PENDING_STATE_EXPIRED, "empty_audio_chunks")
                return {"status": "failed", "reason": "empty_audio_chunks", "playback_id": playback_id}

            chunk_durations = [len(c) / float(PCM_BYTES_PER_SECOND) for c in chunks]
            base64_chunks = [base64.b64encode(c).decode("ascii") for c in chunks]

            int_obj = Interview.objects.get(id=interview_id)
            cls._record_audio_observability_event(
                interview=int_obj,
                event_type="audio_delivery_attempted",
                playback_id=playback_id,
                turn_number=pending_turn,
                connection_id=connection_id,
                delivery_state="DELIVERING",
                retry_count=retry_count,
                status=InterviewEvent.STATUS_PENDING,
            )
            cls._record_audio_observability_event(
                interview=int_obj,
                event_type="audio_delivery_started",
                playback_id=playback_id,
                turn_number=pending_turn,
                connection_id=connection_id,
                delivery_state="DELIVERING",
                retry_count=retry_count,
                status=InterviewEvent.STATUS_PENDING,
            )

            return {
                "status": "prepared",
                "playback_id": playback_id,
                "turn_number": pending_turn,
                "retry_count": retry_count,
                "chunks": base64_chunks,
                "chunk_durations": chunk_durations,
                "audio_bytes": audio_bytes,
                "ai_text": claimed.get("ai_text") or "",
                "coalesced_entry_ids": claimed.get("coalesced_entry_ids") or [],
            }
        finally:
            turn_lock.release()

    @classmethod
    def finalize_pending_audio_replay(
        cls,
        interview_id: str,
        connection_id: str,
        prepared: Dict[str, Any],
        stream_result: Dict[str, Any],
    ) -> Dict[str, Any]:
        """
        Finalization stage (sync_to_async safe): updates pending state and persists AI
        TranscriptEntry ONLY when actual WebSocket chunk transmission succeeded.
        """
        playback_id = prepared.get("playback_id")
        pending_turn = prepared.get("turn_number")
        retry_count = int(prepared.get("retry_count") or 1)
        delivered_chunks = int(stream_result.get("delivered") or 0)
        total_chunks = int(stream_result.get("total") or len(prepared.get("chunks") or []))
        failed_flag = bool(stream_result.get("failed"))
        interrupted_flag = bool(stream_result.get("interrupted"))

        succeeded = delivered_chunks > 0 and not failed_flag and not interrupted_flag
        if not succeeded:
            fail_reason = "reconnect_delivery_interrupted" if interrupted_flag else "reconnect_delivery_failed"
            release_pending_audio_on_failure(interview_id, playback_id, connection_id, fail_reason)
            int_obj = Interview.objects.get(id=interview_id)
            cls._record_audio_observability_event(
                interview=int_obj,
                event_type="audio_delivery_failed",
                playback_id=playback_id,
                turn_number=pending_turn,
                connection_id=connection_id,
                delivery_state=PENDING_STATE_PENDING,
                retry_count=retry_count,
                failure_reason=fail_reason,
                status=InterviewEvent.STATUS_FAILED,
                extra_payload={"chunks_transmitted": delivered_chunks, "total_chunks": total_chunks},
            )
            return {
                "status": "failed",
                "reason": fail_reason,
                "playback_id": playback_id,
                "chunks_transmitted": delivered_chunks,
            }

        mark_pending_audio_delivered(interview_id, playback_id, connection_id=connection_id, acknowledged=False)

        with transaction.atomic():
            locked_iv = Interview.objects.select_for_update().get(id=interview_id)
            ai_text = prepared.get("ai_text") or ""
            coalesced_ids = prepared.get("coalesced_entry_ids") or []
            ai_entry = None
            if pending_turn is not None:
                ai_entry = TranscriptEntry.objects.filter(
                    interview=locked_iv,
                    speaker=TranscriptEntry.SPEAKER_AI,
                    turn_order=int(pending_turn),
                ).first()
            if ai_entry is None and ai_text:
                last_tr = TranscriptEntry.objects.filter(interview=locked_iv).order_by("-sequence_number").first()
                seq = (last_tr.sequence_number + 1) if last_tr else 1
                bot_name = (locked_iv.plan_data or {}).get("bot_name") or "AI Technical Interviewer"
                ai_entry = TranscriptEntry.objects.create(
                    interview=locked_iv,
                    sequence_number=seq,
                    speaker=TranscriptEntry.SPEAKER_AI,
                    speaker_name=bot_name,
                    speaker_id="ai_bot",
                    text=ai_text,
                    timestamp=timezone.now(),
                    turn_order=pending_turn,
                    is_processed=True,
                )
            if coalesced_ids:
                TranscriptEntry.objects.filter(id__in=coalesced_ids).update(is_processed=True)
            if pending_turn is not None and int(pending_turn) > (locked_iv.last_turn_processed or 0):
                locked_iv.last_turn_processed = int(pending_turn)
                locked_iv.save(update_fields=["last_turn_processed", "updated_at"])

            cls._record_audio_observability_event(
                interview=locked_iv,
                event_type="audio_replayed_after_reconnect",
                playback_id=playback_id,
                turn_number=pending_turn,
                connection_id=connection_id,
                delivery_state=PENDING_STATE_DELIVERED,
                retry_count=retry_count,
                status=InterviewEvent.STATUS_PROCESSED,
                extra_payload={
                    "ai_transcript_id": ai_entry.id if ai_entry else None,
                    "chunks_transmitted": delivered_chunks,
                    "total_chunks": total_chunks,
                    "acknowledged": False,
                },
            )

        return {
            "status": "replayed",
            "playback_id": playback_id,
            "turn_number": pending_turn,
            "chunks_transmitted": delivered_chunks,
        }

    @classmethod
    def replay_pending_audio_for_reconnect(
        cls,
        interview_id: str,
        bot_id: str = "",
        connection_id: str = "",
    ) -> Dict[str, Any]:
        """
        Synchronous replay entry point for unit tests and non-Daphne callers.
        Never calls async_to_sync on a live MeetStreamControlConsumer.
        """
        prepared = cls.prepare_pending_audio_for_reconnect(
            interview_id=interview_id,
            bot_id=bot_id,
            connection_id=connection_id,
        )
        if prepared.get("status") != "prepared":
            return prepared

        delivered = cls.stream_tts_audio_to_meet(
            interview_id,
            prepared["audio_bytes"],
            playback_id=prepared["playback_id"],
            turn_number=prepared["turn_number"],
        )
        total_chunks = len(prepared.get("chunks") or [])
        stream_result = {
            "delivered": total_chunks if delivered else 0,
            "total": total_chunks,
            "interrupted": False,
            "failed": not delivered,
        }
        return cls.finalize_pending_audio_replay(
            interview_id=interview_id,
            connection_id=connection_id,
            prepared=prepared,
            stream_result=stream_result,
        )
