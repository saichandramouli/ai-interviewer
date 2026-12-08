import asyncio
import io
import json
import os
import threading
import time
import wave
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from django.contrib.auth import get_user_model
from django.utils import timezone

from candidates.models import Candidate
from interviews.consumers import MeetStreamBridgeManager, MeetStreamControlConsumer
from interviews.models import Interview, InterviewEvent, InterviewQuestion, TranscriptEntry
from interviews.services.dialogue_service import DialogueTurnResponse
from interviews.services.meetstream_service import TranscriptProcessingService
from interviews.services.ws_presence import (
    PENDING_STATE_DELIVERED,
    PENDING_STATE_EXPIRED,
    PENDING_STATE_PENDING,
    PENDING_STATE_SUPERSEDED,
    get_pending_audio_record,
    list_pending_audio_records,
    mark_pending_audio_delivered,
    store_pending_audio,
)
from jobs.models import Job

User = get_user_model()
pytestmark = pytest.mark.django_db(transaction=True)


class _FakeRedis:
    """Thread-safe in-memory Redis stub supporting the pending-audio Lua state machine."""

    def __init__(self):
        self._lock = threading.Lock()
        self._kv = {}
        self._sets = {}

    def set(self, key, value, ex=None, nx=False):
        with self._lock:
            if nx and key in self._kv:
                return False
            self._kv[key] = value
            return True

    def get(self, key):
        with self._lock:
            return self._kv.get(key)

    def sadd(self, key, *values):
        with self._lock:
            s = self._sets.setdefault(key, set())
            for v in values:
                s.add(str(v))
            return len(values)

    def srem(self, key, *values):
        with self._lock:
            s = self._sets.get(key, set())
            for v in values:
                s.discard(str(v))
            return 1

    def smembers(self, key):
        with self._lock:
            return set(self._sets.get(key, set()))

    def expire(self, key, ttl):
        return True

    def close(self):
        return None

    def eval(self, script, numkeys, *args):
        with self._lock:
            key = args[0]
            argv = args[1:]

            # _REFRESH_IF_OWNER_LUA
            if "string.find(raw, '|', 1, true)" in script and "tonumber(ARGV[3])" in script:
                raw = self._kv.get(key)
                if not raw:
                    return 0
                conn_id, val = argv[0], argv[1]
                if not str(raw).startswith(f"{conn_id}|"):
                    return 0
                self._kv[key] = val
                return 1

            # _DELETE_IF_OWNER_LUA
            if "string.find(raw, '|', 1, true)" in script and "redis.call('DEL'" in script:
                raw = self._kv.get(key)
                if not raw:
                    return 0
                conn_id = argv[0]
                if not str(raw).startswith(f"{conn_id}|"):
                    return 0
                del self._kv[key]
                return 1

            raw = self._kv.get(key)
            if not raw:
                return None if "cjson.encode" in script and "retry_count" in script and "DELIVERING" in script and "PENDING" in script else 0
            rec = json.loads(raw)

            # _CLAIM_PENDING_AUDIO_LUA
            if "rec['delivery_state'] ~= 'PENDING'" in script:
                now_epoch = float(argv[0])
                if rec.get("delivery_state") != "PENDING":
                    return None
                if rec.get("expires_at_epoch") and now_epoch >= float(rec["expires_at_epoch"]):
                    rec["delivery_state"] = "EXPIRED"
                    rec["failure_reason"] = "expired_before_claim"
                    self._kv[key] = json.dumps(rec)
                    return None
                retries = int(rec.get("retry_count") or 0)
                max_retries = int(rec.get("max_retries") or 3)
                if retries >= max_retries:
                    rec["delivery_state"] = "EXPIRED"
                    rec["failure_reason"] = "max_retries_exceeded"
                    self._kv[key] = json.dumps(rec)
                    return None
                rec["delivery_state"] = "DELIVERING"
                rec["retry_count"] = retries + 1
                rec["last_delivery_attempt_at"] = argv[1]
                rec["connection_id"] = argv[2]
                encoded = json.dumps(rec)
                self._kv[key] = encoded
                return encoded

            # _RELEASE_PENDING_AUDIO_LUA
            if "rec['delivery_state'] ~= 'DELIVERING'" in script:
                conn_id, now_epoch_s, reason = argv[0], float(argv[1]), argv[2]
                if rec.get("delivery_state") != "DELIVERING":
                    return 0
                if conn_id and rec.get("connection_id") != conn_id:
                    return 0
                retries = int(rec.get("retry_count") or 0)
                max_retries = int(rec.get("max_retries") or 3)
                if (rec.get("expires_at_epoch") and now_epoch_s >= float(rec["expires_at_epoch"])) or retries >= max_retries:
                    rec["delivery_state"] = "EXPIRED"
                    rec["failure_reason"] = reason or "max_retries_or_expired"
                    self._kv[key] = json.dumps(rec)
                    return 2
                rec["delivery_state"] = "PENDING"
                rec["failure_reason"] = reason
                self._kv[key] = json.dumps(rec)
                return 1

            # _MARK_PENDING_TERMINAL_LUA
            if "rec['delivery_state'] = ARGV[1]" in script:
                if rec.get("delivery_state") == "DELIVERED":
                    return 0
                rec["delivery_state"] = argv[0]
                rec["failure_reason"] = argv[1]
                self._kv[key] = json.dumps(rec)
                return 1

            # _MARK_PENDING_DELIVERED_LUA
            ack_iso, conn_id = argv[0], argv[1]
            if rec.get("delivery_state") == "DELIVERED":
                if ack_iso and not rec.get("acknowledged_at"):
                    rec["acknowledged_at"] = ack_iso
                    self._kv[key] = json.dumps(rec)
                    return 2
                return 1
            rec["delivery_state"] = "DELIVERED"
            if ack_iso:
                rec["acknowledged_at"] = ack_iso
            if conn_id:
                rec["connection_id"] = conn_id
            rec["failure_reason"] = ""
            self._kv[key] = json.dumps(rec)
            return 1


def _make_wav_bytes(duration_ms: int = 300) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(48000)
        wf.writeframes(b"\x01\x00" * int(48000 * duration_ms / 1000))
    return buf.getvalue()


def _create_live_interview(suffix="p2"):
    recruiter = User.objects.create_user(email=f"rec_{suffix}@example.com", password="TestPassword123!")
    candidate = Candidate.objects.create(
        full_name=f"Candidate {suffix}",
        email=f"cand_{suffix}@example.com",
        consent_status=Candidate.CONSENT_GRANTED,
        consent_recorded_at=timezone.now(),
        consent_method="Candidate Web Portal Consent Form (MeetStream)",
        created_by=recruiter,
    )
    job = Job.objects.create(title="Python Backend Developer", description="Python", created_by=recruiter)
    iv = Interview.objects.create(
        candidate=candidate,
        job=job,
        created_by=recruiter,
        status=Interview.STATUS_IN_PROGRESS,
        bot_status="in_call",
        meetstream_bot_id=f"bot_{suffix}",
        meetstream_webhook_token=f"tok_{suffix}",
        last_turn_processed=1,
        plan_data={"introduction": "Hello", "closing_statement": "Goodbye"},
    )
    q1 = InterviewQuestion.objects.create(interview=iv, sequence_number=1, question_text="What is a list vs tuple?")
    q2 = InterviewQuestion.objects.create(interview=iv, sequence_number=2, question_text="What is a DRF serializer?")
    cand_entry = TranscriptEntry.objects.create(
        interview=iv,
        sequence_number=1,
        speaker=TranscriptEntry.SPEAKER_CANDIDATE,
        text="A list is mutable and a tuple is immutable.",
        timestamp=timezone.now(),
        is_processed=False,
    )
    return iv, q1, q2, cand_entry


def _mock_tts_and_dialogue(ai_message="Great, what is a DRF serializer?", q_id=None):
    tts_mock = MagicMock()
    tts_mock.synthesize.return_value = SimpleNamespace(audio_bytes=_make_wav_bytes(), provider_name="mock")
    dlg_mock = MagicMock()
    dlg_mock.last_call_metrics = {"fallback_used": False}
    dlg_mock.generate_dialogue_turn.return_value = DialogueTurnResponse(
        message=ai_message,
        response_type="question",
        next_action="continue",
        related_question_id=q_id,
    )
    return tts_mock, dlg_mock


def test_a_normal_delivery_and_ack_leaves_no_pending_replay():
    MeetStreamBridgeManager.clear_all()
    fake_redis = _FakeRedis()
    iv, q1, q2, entry = _create_live_interview("norm")
    bridge = MagicMock()
    bridge.bot_id = iv.meetstream_bot_id
    bridge._interrupted = False
    bridge.send_audio_chunk = AsyncMock(return_value=True)
    MeetStreamBridgeManager.register(str(iv.id), iv.meetstream_bot_id, bridge)
    tts_mock, dlg_mock = _mock_tts_and_dialogue(q_id=q2.id)

    with patch("interviews.services.ws_presence._open_redis_client", return_value=fake_redis), \
         patch("interviews.services.meetstream_service.SpeechProviderFactory.get_tts_provider", return_value=tts_mock), \
         patch("interviews.services.meetstream_service.NemotronDialogueService", return_value=dlg_mock):
        ai_entry = TranscriptProcessingService.process_candidate_turn(str(iv.id), entry.id)

    assert ai_entry is not None
    assert list_pending_audio_records(str(iv.id)) == []
    consumer = MeetStreamControlConsumer()
    consumer.interview_id = str(iv.id)
    consumer.bot_id = iv.meetstream_bot_id
    consumer._connection_id = "conn_norm"
    with patch("interviews.services.ws_presence._open_redis_client", return_value=fake_redis):
        consumer._record_audio_ack_and_mark_delivered(str(iv.id), "pb_norm", 2, "conn_norm")
    assert InterviewEvent.objects.filter(interview=iv, event_type="audio_delivery_acknowledged").count() == 1


def test_b_and_c_disconnected_stores_pending_then_reconnect_replays_and_acks():
    MeetStreamBridgeManager.clear_all()
    fake_redis = _FakeRedis()
    iv, q1, q2, entry = _create_live_interview("reconn")
    tts_mock, dlg_mock = _mock_tts_and_dialogue(q_id=q2.id)

    # B. WebSocket unavailable -> stored as PENDING, no AI TranscriptEntry yet
    with patch("interviews.services.ws_presence._open_redis_client", return_value=fake_redis), \
         patch("interviews.services.meetstream_service.verify_active_ws_presence", return_value={"active": False, "reason": "missing_or_expired_presence"}), \
         patch("interviews.services.meetstream_service.SpeechProviderFactory.get_tts_provider", return_value=tts_mock), \
         patch("interviews.services.meetstream_service.NemotronDialogueService", return_value=dlg_mock):
        ai_entry = TranscriptProcessingService.process_candidate_turn(str(iv.id), entry.id)

    assert ai_entry is None
    assert TranscriptEntry.objects.filter(interview=iv, speaker=TranscriptEntry.SPEAKER_AI).count() == 0
    with patch("interviews.services.ws_presence._open_redis_client", return_value=fake_redis):
        pending = list_pending_audio_records(str(iv.id))
    assert len(pending) == 1
    assert pending[0]["delivery_state"] == PENDING_STATE_PENDING
    assert InterviewEvent.objects.filter(interview=iv, event_type="audio_pending_stored").count() == 1

    # C. Reconnect -> replay delivers audio, creates AI TranscriptEntry, and ACK marks DELIVERED
    bridge = MagicMock()
    bridge.bot_id = iv.meetstream_bot_id
    bridge._connection_id = "conn_reconn_2"
    bridge._interrupted = False
    bridge.send_audio_chunk = AsyncMock(return_value=True)
    MeetStreamBridgeManager.register(str(iv.id), iv.meetstream_bot_id, bridge)

    with patch("interviews.services.ws_presence._open_redis_client", return_value=fake_redis):
        res = TranscriptProcessingService.replay_pending_audio_for_reconnect(
            str(iv.id), bot_id=iv.meetstream_bot_id, connection_id="conn_reconn_2"
        )
        rec = get_pending_audio_record(str(iv.id), pending[0]["playback_id"])
        mark_pending_audio_delivered(str(iv.id), pending[0]["playback_id"], connection_id="conn_reconn_2", acknowledged=True)
        rec_acked = get_pending_audio_record(str(iv.id), pending[0]["playback_id"])

    assert res["status"] == "replayed"
    assert rec["delivery_state"] == PENDING_STATE_DELIVERED
    assert rec_acked["acknowledged_at"] is not None
    assert TranscriptEntry.objects.filter(interview=iv, speaker=TranscriptEntry.SPEAKER_AI).count() == 1
    assert InterviewEvent.objects.filter(interview=iv, event_type="audio_replayed_after_reconnect").count() == 1


def test_d_and_e_duplicate_reconnect_and_duplicate_ack_are_idempotent():
    MeetStreamBridgeManager.clear_all()
    fake_redis = _FakeRedis()
    iv, _, q2, entry = _create_live_interview("dup")
    bridge = MagicMock()
    bridge.bot_id = iv.meetstream_bot_id
    bridge._connection_id = "conn_dup"
    bridge._interrupted = False
    bridge.send_audio_chunk = AsyncMock(return_value=True)
    MeetStreamBridgeManager.register(str(iv.id), iv.meetstream_bot_id, bridge)

    with patch("interviews.services.ws_presence._open_redis_client", return_value=fake_redis):
        store_pending_audio(str(iv.id), "pb_dup", _make_wav_bytes(), turn_number=2, question_id=q2.id, ai_text="Next Q", candidate_entry_id=entry.id)
        r1 = TranscriptProcessingService.replay_pending_audio_for_reconnect(str(iv.id), iv.meetstream_bot_id, "conn_dup")
        r2 = TranscriptProcessingService.replay_pending_audio_for_reconnect(str(iv.id), iv.meetstream_bot_id, "conn_dup")

    assert r1["status"] == "replayed"
    assert r2["status"] == "noop"
    assert TranscriptEntry.objects.filter(interview=iv, speaker=TranscriptEntry.SPEAKER_AI).count() == 1

    # Duplicate ACK
    consumer = MeetStreamControlConsumer()
    consumer.interview_id = str(iv.id)
    consumer.bot_id = iv.meetstream_bot_id
    consumer._connection_id = "conn_dup"
    with patch("interviews.services.ws_presence._open_redis_client", return_value=fake_redis):
        consumer._record_audio_ack_and_mark_delivered(str(iv.id), "pb_dup", 2, "conn_dup")
        consumer._record_audio_ack_and_mark_delivered(str(iv.id), "pb_dup", 2, "conn_dup")
    assert InterviewEvent.objects.filter(interview=iv, event_type="audio_delivery_acknowledged").count() == 1


def test_f_g_h_stale_ended_and_expired_audio_are_not_replayed():
    fake_redis = _FakeRedis()

    # F. Stale audio (candidate advanced to newer turn)
    iv_f, _, q2_f, entry_f = _create_live_interview("stale")
    iv_f.last_turn_processed = 3
    iv_f.save(update_fields=["last_turn_processed"])
    with patch("interviews.services.ws_presence._open_redis_client", return_value=fake_redis):
        store_pending_audio(str(iv_f.id), "pb_stale", _make_wav_bytes(), turn_number=2, question_id=q2_f.id, ai_text="Old Q", candidate_entry_id=entry_f.id)
        res_f = TranscriptProcessingService.replay_pending_audio_for_reconnect(str(iv_f.id), iv_f.meetstream_bot_id, "conn_f")
        rec_f = get_pending_audio_record(str(iv_f.id), "pb_stale")
    assert res_f["status"] == "ignored"
    assert res_f["reason"] == "candidate_advanced_to_newer_turn"
    assert rec_f["delivery_state"] == PENDING_STATE_SUPERSEDED

    # G. Interview ended
    iv_g, _, q2_g, entry_g = _create_live_interview("ended")
    iv_g.status = Interview.STATUS_COMPLETED
    iv_g.save(update_fields=["status"])
    with patch("interviews.services.ws_presence._open_redis_client", return_value=fake_redis):
        store_pending_audio(str(iv_g.id), "pb_ended", _make_wav_bytes(), turn_number=2, question_id=q2_g.id, ai_text="Ended Q", candidate_entry_id=entry_g.id)
        res_g = TranscriptProcessingService.replay_pending_audio_for_reconnect(str(iv_g.id), iv_g.meetstream_bot_id, "conn_g")
        rec_g = get_pending_audio_record(str(iv_g.id), "pb_ended")
    assert res_g["status"] == "ignored"
    assert rec_g["delivery_state"] == PENDING_STATE_EXPIRED

    # H. Expired audio
    iv_h, _, q2_h, entry_h = _create_live_interview("exp")
    with patch("interviews.services.ws_presence._open_redis_client", return_value=fake_redis):
        store_pending_audio(str(iv_h.id), "pb_exp", _make_wav_bytes(), turn_number=2, question_id=q2_h.id, ai_text="Exp Q", candidate_entry_id=entry_h.id)
        raw = json.loads(fake_redis.get(f"meetstream:pending_audio:{iv_h.id}:pb_exp"))
        raw["expires_at_epoch"] = time.time() - 5
        fake_redis.set(f"meetstream:pending_audio:{iv_h.id}:pb_exp", json.dumps(raw))
        res_h = TranscriptProcessingService.replay_pending_audio_for_reconnect(str(iv_h.id), iv_h.meetstream_bot_id, "conn_h")
        rec_h = get_pending_audio_record(str(iv_h.id), "pb_exp")
    assert res_h["status"] == "ignored"
    assert rec_h["delivery_state"] == PENDING_STATE_EXPIRED


def test_i_redis_failure_does_not_falsely_report_success():
    iv, _, q2, entry = _create_live_interview("redis_err")
    with patch("interviews.services.ws_presence._open_redis_client", side_effect=ConnectionError("redis down")):
        res = store_pending_audio(str(iv.id), "pb_err", _make_wav_bytes(), turn_number=2, question_id=q2.id, ai_text="Q", candidate_entry_id=entry.id)
        replay_res = TranscriptProcessingService.replay_pending_audio_for_reconnect(str(iv.id), iv.meetstream_bot_id, "conn_err")
    assert res["stored"] is False
    assert res["reason"] == "redis_error"
    assert replay_res["status"] == "noop"


def test_j_concurrent_reconnect_only_one_owner_claims_playback():
    MeetStreamBridgeManager.clear_all()
    fake_redis = _FakeRedis()
    iv, _, q2, entry = _create_live_interview("conc")
    bridge = MagicMock()
    bridge.bot_id = iv.meetstream_bot_id
    bridge._connection_id = "conn_1"
    bridge._interrupted = False
    bridge.send_audio_chunk = AsyncMock(return_value=True)
    MeetStreamBridgeManager.register(str(iv.id), iv.meetstream_bot_id, bridge)

    with patch("interviews.services.ws_presence._open_redis_client", return_value=fake_redis):
        store_pending_audio(str(iv.id), "pb_conc", _make_wav_bytes(), turn_number=2, question_id=q2.id, ai_text="Conc Q", candidate_entry_id=entry.id)
        # Simulate conn_1 claiming while conn_2 also attempts replay
        from interviews.services.ws_presence import claim_pending_audio_for_delivery
        claimed = claim_pending_audio_for_delivery(str(iv.id), "pb_conc", "conn_1")
        assert claimed is not None
        r2 = TranscriptProcessingService.replay_pending_audio_for_reconnect(str(iv.id), iv.meetstream_bot_id, "conn_2")
    assert r2["status"] == "ignored"
    assert r2["reason"] == "claim_rejected_or_concurrent"


@pytest.mark.asyncio
async def test_phase2_1_a_and_c_real_consumer_event_loop_replay():
    from asgiref.sync import sync_to_async
    from interviews.services.ws_presence import claim_pending_audio_for_delivery

    MeetStreamBridgeManager.clear_all()
    fake_redis = _FakeRedis()
    iv, _, q2, entry = await sync_to_async(_create_live_interview)("p21_real")

    with patch("interviews.services.ws_presence._open_redis_client", return_value=fake_redis):
        store_pending_audio(
            str(iv.id),
            "pb_p21_real",
            _make_wav_bytes(500),
            turn_number=2,
            question_id=q2.id,
            ai_text="Explain DRF serializers.",
            candidate_entry_id=entry.id,
            coalesced_entry_ids=[entry.id],
        )

    consumer = MeetStreamControlConsumer()
    consumer.interview_id = str(iv.id)
    consumer.bot_id = iv.meetstream_bot_id
    consumer._connection_id = "conn_p21_real"
    consumer.channel_name = "test_chan_p21"
    consumer.group_name = f"meetstream_bridge_{iv.id}"
    consumer.channel_layer = MagicMock()
    consumer.channel_layer.group_discard = AsyncMock()
    consumer._connected_at_epoch = time.time()
    consumer._last_activity_epoch = time.time()

    owning_loop = asyncio.get_running_loop()
    observed_loops = []
    sent_frames = []

    async def _fake_send(text_data=None, bytes_data=None):
        observed_loops.append(asyncio.get_running_loop())
        sent_frames.append(json.loads(text_data))

    consumer.send = _fake_send
    MeetStreamBridgeManager.register(str(iv.id), iv.meetstream_bot_id, consumer)

    with patch("interviews.services.ws_presence._open_redis_client", return_value=fake_redis), \
         patch("interviews.consumers.refresh_ws_presence", return_value=True), \
         patch.object(consumer, "_record_transport_ready_and_check_greeting", return_value=False):
        await consumer.receive(text_data=json.dumps({"type": "ready", "bot_id": iv.meetstream_bot_id}))
        assert getattr(consumer, "_replay_task", None) is not None
        await consumer._replay_task

    assert all(lp is owning_loop for lp in observed_loops)
    sendaudio_frames = [f for f in sent_frames if f.get("command") == "sendaudio"]
    assert len(sendaudio_frames) == 2

    with patch("interviews.services.ws_presence._open_redis_client", return_value=fake_redis):
        rec = get_pending_audio_record(str(iv.id), "pb_p21_real")
    assert rec["delivery_state"] == PENDING_STATE_DELIVERED
    assert rec["acknowledged_at"] is None
    assert await TranscriptEntry.objects.filter(interview=iv, speaker=TranscriptEntry.SPEAKER_AI).acount() == 1
    assert await InterviewEvent.objects.filter(interview=iv, event_type="audio_replayed_after_reconnect").acount() == 1


@pytest.mark.asyncio
async def test_phase2_1_b_failed_replay_returns_to_pending_without_fake_transcript():
    from asgiref.sync import sync_to_async

    MeetStreamBridgeManager.clear_all()
    fake_redis = _FakeRedis()
    iv, _, q2, entry = await sync_to_async(_create_live_interview)("p21_fail")

    with patch("interviews.services.ws_presence._open_redis_client", return_value=fake_redis):
        store_pending_audio(
            str(iv.id),
            "pb_p21_fail",
            _make_wav_bytes(500),
            turn_number=2,
            question_id=q2.id,
            ai_text="Should not become transcript",
            candidate_entry_id=entry.id,
        )

    consumer = MeetStreamControlConsumer()
    consumer.interview_id = str(iv.id)
    consumer.bot_id = iv.meetstream_bot_id
    consumer._connection_id = "conn_p21_fail"
    consumer.channel_name = "test_chan_fail"
    consumer.group_name = f"meetstream_bridge_{iv.id}"
    consumer.channel_layer = MagicMock()
    consumer.channel_layer.group_discard = AsyncMock()
    consumer._connected_at_epoch = time.time()
    consumer._last_activity_epoch = time.time()

    async def _failing_send(text_data=None, bytes_data=None):
        data = json.loads(text_data)
        if data.get("command") == "sendaudio":
            raise RuntimeError("simulated socket write failure")

    consumer.send = _failing_send
    MeetStreamBridgeManager.register(str(iv.id), iv.meetstream_bot_id, consumer)

    with patch("interviews.services.ws_presence._open_redis_client", return_value=fake_redis), \
         patch("interviews.consumers.refresh_ws_presence", return_value=True), \
         patch("interviews.consumers.remove_ws_presence_if_owner", return_value=True), \
         patch.object(consumer, "_record_transport_ready_and_check_greeting", return_value=False):
        await consumer.receive(text_data=json.dumps({"type": "ready", "bot_id": iv.meetstream_bot_id}))
        await consumer._replay_task

    with patch("interviews.services.ws_presence._open_redis_client", return_value=fake_redis):
        rec = get_pending_audio_record(str(iv.id), "pb_p21_fail")
    assert rec["delivery_state"] == PENDING_STATE_PENDING
    assert rec["retry_count"] == 1
    assert await TranscriptEntry.objects.filter(interview=iv, speaker=TranscriptEntry.SPEAKER_AI).acount() == 0
    assert await InterviewEvent.objects.filter(interview=iv, event_type="audio_delivery_failed").acount() == 1


@pytest.mark.asyncio
async def test_phase2_1_d_concurrent_real_consumers_only_one_owns_replay():
    from asgiref.sync import sync_to_async

    MeetStreamBridgeManager.clear_all()
    fake_redis = _FakeRedis()
    iv, _, q2, entry = await sync_to_async(_create_live_interview)("p21_conc")

    with patch("interviews.services.ws_presence._open_redis_client", return_value=fake_redis):
        store_pending_audio(
            str(iv.id),
            "pb_p21_conc",
            _make_wav_bytes(300),
            turn_number=2,
            question_id=q2.id,
            ai_text="Concurrent Q",
            candidate_entry_id=entry.id,
        )

    def _make_consumer(conn_id):
        c = MeetStreamControlConsumer()
        c.interview_id = str(iv.id)
        c.bot_id = iv.meetstream_bot_id
        c._connection_id = conn_id
        c.channel_name = f"chan_{conn_id}"
        c.group_name = f"meetstream_bridge_{iv.id}"
        c.channel_layer = MagicMock()
        c.channel_layer.group_discard = AsyncMock()
        c._connected_at_epoch = time.time()
        c._last_activity_epoch = time.time()
        c.send = AsyncMock()
        return c

    c1 = _make_consumer("conn_c1")
    c2 = _make_consumer("conn_c2")
    # Register c2 last as active bridge; c1's prepare sees connection_superseded or only one claims
    MeetStreamBridgeManager.register(str(iv.id), iv.meetstream_bot_id, c2)

    with patch("interviews.services.ws_presence._open_redis_client", return_value=fake_redis), \
         patch("interviews.consumers.refresh_ws_presence", return_value=True), \
         patch.object(c1, "_record_transport_ready_and_check_greeting", return_value=False), \
         patch.object(c2, "_record_transport_ready_and_check_greeting", return_value=False):
        await asyncio.gather(
            c1.receive(text_data=json.dumps({"type": "ready", "bot_id": iv.meetstream_bot_id})),
            c2.receive(text_data=json.dumps({"type": "ready", "bot_id": iv.meetstream_bot_id})),
        )
        for c in (c1, c2):
            if getattr(c, "_replay_task", None):
                await c._replay_task

    assert await TranscriptEntry.objects.filter(interview=iv, speaker=TranscriptEntry.SPEAKER_AI).acount() == 1


@pytest.mark.skipif(
    os.getenv("RUN_LIVE_MEMURAI_TESTS") != "1",
    reason="Opt-in Memurai integration test: set RUN_LIVE_MEMURAI_TESTS=1 when Memurai is running",
)
def test_phase2_1_e_live_memurai_lua_state_machine():
    from interviews.services.ws_presence import (
        claim_pending_audio_for_delivery,
        release_pending_audio_on_failure,
    )

    iv_id = f"memurai-test-{int(time.time())}"
    pb_id = "pb_mem_1"
    res = store_pending_audio(iv_id, pb_id, _make_wav_bytes(), turn_number=1, ai_text="Memurai test")
    assert res["stored"] is True
    c1 = claim_pending_audio_for_delivery(iv_id, pb_id, "conn_m1")
    assert c1 is not None and c1["delivery_state"] == "DELIVERING"
    assert release_pending_audio_on_failure(iv_id, pb_id, "conn_m1", "test_fail") == 1
    c2 = claim_pending_audio_for_delivery(iv_id, pb_id, "conn_m2")
    assert c2 is not None and c2["retry_count"] == 2
    assert mark_pending_audio_delivered(iv_id, pb_id, "conn_m2", acknowledged=True) == 1
    assert mark_pending_audio_delivered(iv_id, pb_id, "conn_m2", acknowledged=True) == 1


_IN_MEMORY_CHANNEL_LAYER = {
    "default": {
        "BACKEND": "channels.layers.InMemoryChannelLayer",
    }
}


@pytest.mark.asyncio
async def test_asgi_full_handshake_and_pending_audio_replay():
    from asgiref.sync import sync_to_async
    from channels.testing import WebsocketCommunicator
    from django.test import override_settings
    from config.asgi import application
    from interviews.services.ws_presence import get_presence_key

    MeetStreamBridgeManager.clear_all()
    fake_redis = _FakeRedis()
    iv, _, q2, entry = await sync_to_async(_create_live_interview)("asgi_ok")
    await InterviewEvent.objects.acreate(
        interview=iv,
        idempotency_key=f"admitted_{iv.id}",
        event_type="meetstream_meeting_admitted",
        processing_status=InterviewEvent.STATUS_PROCESSED,
        payload={"greeting_dispatch_claimed": True},
    )

    with patch("interviews.services.ws_presence._open_redis_client", return_value=fake_redis):
        store_res = store_pending_audio(
            str(iv.id),
            "pb_asgi_ok",
            _make_wav_bytes(500),
            turn_number=2,
            question_id=q2.id,
            ai_text="What is a DRF serializer?",
            candidate_entry_id=entry.id,
            coalesced_entry_ids=[entry.id],
        )
        assert store_res["stored"] is True, f"Failed to store pending audio: {store_res}"

    path = f"/meetstream/control/{iv.id}/{iv.meetstream_webhook_token}/"
    with override_settings(CHANNEL_LAYERS=_IN_MEMORY_CHANNEL_LAYER), \
         patch("interviews.services.ws_presence._open_redis_client", return_value=fake_redis):
        communicator = WebsocketCommunicator(application, path)
        connected, _ = await communicator.connect()
        assert connected is True, "Expected full-ASGI WebsocketCommunicator connection to be accepted"

        bridge = MeetStreamBridgeManager.get_bridge(str(iv.id))
        assert bridge is not None, "Consumer was not registered in MeetStreamBridgeManager"
        assert fake_redis.get(get_presence_key(str(iv.id))) is not None, "Redis presence was not registered"

        await communicator.send_json_to({"type": "ready", "bot_id": iv.meetstream_bot_id})
        ack = await communicator.receive_json_from(timeout=3.0)
        assert ack["type"] == "ready_ack", f"Expected ready_ack, got {ack}"
        assert ack["bot_id"] == iv.meetstream_bot_id

        chunk_1 = await communicator.receive_json_from(timeout=3.0)
        assert chunk_1["command"] == "sendaudio", f"Chunk 1 was not sendaudio: {chunk_1}"
        # Send MeetStream sendaudio command-acceptance ACK with exact playback_id
        await communicator.send_json_to({"type": "sendaudio", "bot_id": iv.meetstream_bot_id, "playback_id": "pb_asgi_ok", "status": "sent"})
        chunk_2 = await communicator.receive_json_from(timeout=3.0)
        for idx, frame in enumerate((chunk_1, chunk_2), start=1):
            assert frame["command"] == "sendaudio", f"Chunk {idx} was not sendaudio: {frame}"
            assert frame["bot_id"] == iv.meetstream_bot_id
            assert frame["sample_rate"] == 48000
            assert frame["encoding"] == "pcm16"
            assert frame["channels"] == 1

        assert getattr(bridge, "_replay_task", None) is not None, "Replay task was not scheduled"
        await asyncio.wait_for(bridge._replay_task, timeout=3.0)

        for _ in range(20):
            if await InterviewEvent.objects.filter(interview=iv, event_type="audio_delivery_acknowledged").acount() == 1:
                break
            await asyncio.sleep(0.02)

        rec_after_ack = get_pending_audio_record(str(iv.id), "pb_asgi_ok")
        assert rec_after_ack["delivery_state"] == PENDING_STATE_DELIVERED
        assert rec_after_ack["acknowledged_at"] is not None, "Expected acknowledged_at after sendaudio status=sent"
        ack_evt = await InterviewEvent.objects.filter(interview=iv, event_type="audio_delivery_acknowledged").afirst()
        assert ack_evt is not None, "Expected audio_delivery_acknowledged InterviewEvent"
        assert await TranscriptEntry.objects.filter(interview=iv, speaker=TranscriptEntry.SPEAKER_AI, turn_order=2).acount() == 1
        assert await InterviewEvent.objects.filter(interview=iv, event_type="audio_replayed_after_reconnect").acount() == 1

        await communicator.disconnect()
        assert bridge._heartbeat_task.done() or bridge._heartbeat_task.cancelled(), "Heartbeat task should stop on disconnect"
        assert fake_redis.get(get_presence_key(str(iv.id))) is None, "Redis presence should be removed on disconnect"
        assert MeetStreamBridgeManager.get_bridge(str(iv.id)) is None, "Bridge should be unregistered on disconnect"


@pytest.mark.asyncio
async def test_asgi_invalid_token_rejected():
    from asgiref.sync import sync_to_async
    from channels.testing import WebsocketCommunicator
    from django.test import override_settings
    from config.asgi import application

    MeetStreamBridgeManager.clear_all()
    iv, _, _, _ = await sync_to_async(_create_live_interview)("asgi_badtok")
    path = f"/meetstream/control/{iv.id}/invalid_token_999/"

    with override_settings(CHANNEL_LAYERS=_IN_MEMORY_CHANNEL_LAYER):
        communicator = WebsocketCommunicator(application, path)
        connected, close_code = await communicator.connect()
        assert connected is False, "Invalid token must be rejected by MeetStreamControlConsumer"
        assert close_code == 4401, f"Expected close code 4401 for auth failure, got {close_code}"
        assert MeetStreamBridgeManager.get_bridge(str(iv.id)) is None


@pytest.mark.asyncio
async def test_asgi_disconnect_ownership_safe_cleanup():
    from asgiref.sync import sync_to_async
    from channels.testing import WebsocketCommunicator
    from django.test import override_settings
    from config.asgi import application
    from interviews.services.ws_presence import get_presence_key

    MeetStreamBridgeManager.clear_all()
    fake_redis = _FakeRedis()
    iv, _, _, _ = await sync_to_async(_create_live_interview)("asgi_own")
    path = f"/meetstream/control/{iv.id}/{iv.meetstream_webhook_token}/"

    with override_settings(CHANNEL_LAYERS=_IN_MEMORY_CHANNEL_LAYER), \
         patch("interviews.services.ws_presence._open_redis_client", return_value=fake_redis):
        comm1 = WebsocketCommunicator(application, path)
        ok1, _ = await comm1.connect()
        assert ok1 is True
        bridge1 = MeetStreamBridgeManager.get_bridge(str(iv.id))

        comm2 = WebsocketCommunicator(application, path)
        ok2, _ = await comm2.connect()
        assert ok2 is True
        bridge2 = MeetStreamBridgeManager.get_bridge(str(iv.id))
        assert bridge2 is not bridge1

        # Disconnecting older consumer must NOT evict newer consumer's bridge or Redis presence
        await comm1.disconnect()
        assert MeetStreamBridgeManager.get_bridge(str(iv.id)) is bridge2
        raw_presence = fake_redis.get(get_presence_key(str(iv.id)))
        assert raw_presence is not None and raw_presence.startswith(f"{bridge2._connection_id}|")

        # Disconnecting owning consumer cleans up everything
        await comm2.disconnect()
        assert bridge2._heartbeat_task.done() or bridge2._heartbeat_task.cancelled()
        assert fake_redis.get(get_presence_key(str(iv.id))) is None
        assert MeetStreamBridgeManager.get_bridge(str(iv.id)) is None


@pytest.mark.asyncio
async def test_asgi_disconnect_during_replay_releases_to_pending_without_fake_transcript():
    from asgiref.sync import sync_to_async
    from channels.testing import WebsocketCommunicator
    from django.test import override_settings
    from config.asgi import application

    MeetStreamBridgeManager.clear_all()
    fake_redis = _FakeRedis()
    iv, _, q2, entry = await sync_to_async(_create_live_interview)("asgi_int")
    await InterviewEvent.objects.acreate(
        interview=iv,
        idempotency_key=f"admitted_{iv.id}",
        event_type="meetstream_meeting_admitted",
        processing_status=InterviewEvent.STATUS_PROCESSED,
        payload={"greeting_dispatch_claimed": True},
    )

    with patch("interviews.services.ws_presence._open_redis_client", return_value=fake_redis):
        store_pending_audio(
            str(iv.id),
            "pb_asgi_int",
            _make_wav_bytes(2000),  # 8 chunks (~1.6s paced)
            turn_number=2,
            question_id=q2.id,
            ai_text="Should not be persisted if interrupted mid-replay",
            candidate_entry_id=entry.id,
        )

    path = f"/meetstream/control/{iv.id}/{iv.meetstream_webhook_token}/"
    with override_settings(CHANNEL_LAYERS=_IN_MEMORY_CHANNEL_LAYER), \
         patch("interviews.services.ws_presence._open_redis_client", return_value=fake_redis):
        communicator = WebsocketCommunicator(application, path)
        ok, _ = await communicator.connect()
        assert ok is True
        bridge = MeetStreamBridgeManager.get_bridge(str(iv.id))

        await communicator.send_json_to({"type": "ready", "bot_id": iv.meetstream_bot_id})
        ack = await communicator.receive_json_from(timeout=3.0)
        assert ack["type"] == "ready_ack"

        # Receive first chunk, then disconnect while replay is still in progress
        first_chunk = await communicator.receive_json_from(timeout=3.0)
        assert first_chunk["command"] == "sendaudio"
        await communicator.disconnect()

        assert getattr(bridge, "_replay_task", None) is not None
        await asyncio.wait_for(bridge._replay_task, timeout=3.0)
        assert bridge._interrupted is True

        rec = get_pending_audio_record(str(iv.id), "pb_asgi_int")
        assert rec["delivery_state"] == PENDING_STATE_PENDING, f"Expected PENDING after interrupted replay, got {rec}"
        assert rec["retry_count"] == 1
        assert await TranscriptEntry.objects.filter(interview=iv, speaker=TranscriptEntry.SPEAKER_AI).acount() == 0
        assert await InterviewEvent.objects.filter(interview=iv, event_type="audio_delivery_failed").acount() == 1


@pytest.mark.asyncio
async def test_phase2_2_a_late_uncorrelated_ack_after_streaming_completes():
    from asgiref.sync import sync_to_async
    from channels.testing import WebsocketCommunicator
    from django.test import override_settings
    from config.asgi import application

    MeetStreamBridgeManager.clear_all()
    fake_redis = _FakeRedis()
    iv, _, q2, entry = await sync_to_async(_create_live_interview)("p22_late")
    with patch("interviews.services.ws_presence._open_redis_client", return_value=fake_redis):
        store_pending_audio(
            str(iv.id), "pb_p22_late", _make_wav_bytes(300), turn_number=2,
            question_id=q2.id, ai_text="Late ACK Q", candidate_entry_id=entry.id,
        )

    path = f"/meetstream/control/{iv.id}/{iv.meetstream_webhook_token}/"
    with override_settings(CHANNEL_LAYERS=_IN_MEMORY_CHANNEL_LAYER), \
         patch("interviews.services.ws_presence._open_redis_client", return_value=fake_redis):
        comm = WebsocketCommunicator(application, path)
        ok, _ = await comm.connect()
        assert ok is True
        bridge = MeetStreamBridgeManager.get_bridge(str(iv.id))
        res = await bridge.stream_audio_chunks(["AAAA"], chunk_durations=[0.01], playback_id="pb_p22_late", turn_number=2)
        assert res["delivered"] == 1
        assert bridge._active_playback_id is None
        assert "pb_p22_late" in bridge._recent_playbacks

        # Late ACK without playback_id must record uncorrelated telemetry, NOT acknowledge playback
        await comm.send_json_to({"command": "sendaudio", "bot_id": iv.meetstream_bot_id, "status": "sent"})
        for _ in range(20):
            if await InterviewEvent.objects.filter(interview=iv, event_type="audio_transport_ack_uncorrelated").acount() == 1:
                break
            await asyncio.sleep(0.02)

        assert await InterviewEvent.objects.filter(interview=iv, event_type="audio_transport_ack_uncorrelated").acount() == 1
        assert await InterviewEvent.objects.filter(interview=iv, event_type="audio_delivery_acknowledged").acount() == 0
        rec = get_pending_audio_record(str(iv.id), "pb_p22_late")
        assert rec["acknowledged_at"] is None
        await comm.disconnect()


@pytest.mark.asyncio
async def test_phase2_2_b_consecutive_turns_uncorrelated_acks_not_suppressed_or_misattributed():
    from asgiref.sync import sync_to_async
    from channels.testing import WebsocketCommunicator
    from django.test import override_settings
    from config.asgi import application

    MeetStreamBridgeManager.clear_all()
    fake_redis = _FakeRedis()
    iv, _, _, _ = await sync_to_async(_create_live_interview)("p22_consec")
    path = f"/meetstream/control/{iv.id}/{iv.meetstream_webhook_token}/"

    with override_settings(CHANNEL_LAYERS=_IN_MEMORY_CHANNEL_LAYER), \
         patch("interviews.services.ws_presence._open_redis_client", return_value=fake_redis):
        comm = WebsocketCommunicator(application, path)
        ok, _ = await comm.connect()
        assert ok is True
        bridge = MeetStreamBridgeManager.get_bridge(str(iv.id))

        await bridge.stream_audio_chunks(["AAAA"], chunk_durations=[0.01], playback_id="pb_turn1", turn_number=1)
        await comm.send_json_to({"command": "sendaudio", "bot_id": iv.meetstream_bot_id, "status": "sent"})

        await bridge.stream_audio_chunks(["BBBB"], chunk_durations=[0.01], playback_id="pb_turn2", turn_number=2)
        await comm.send_json_to({"command": "sendaudio", "bot_id": iv.meetstream_bot_id, "status": "sent"})

        for _ in range(20):
            if await InterviewEvent.objects.filter(interview=iv, event_type="audio_transport_ack_uncorrelated").acount() == 2:
                break
            await asyncio.sleep(0.02)

        assert bridge.acked_sent_count == 2
        assert await InterviewEvent.objects.filter(interview=iv, event_type="audio_transport_ack_uncorrelated").acount() == 2
        assert await InterviewEvent.objects.filter(interview=iv, event_type="audio_delivery_acknowledged").acount() == 0
        await comm.disconnect()


@pytest.mark.asyncio
async def test_phase2_2_c_d_e_exact_id_unknown_id_and_duplicate_ack():
    from asgiref.sync import sync_to_async
    from channels.testing import WebsocketCommunicator
    from django.test import override_settings
    from config.asgi import application

    MeetStreamBridgeManager.clear_all()
    fake_redis = _FakeRedis()
    iv, _, q2, entry = await sync_to_async(_create_live_interview)("p22_exact")
    with patch("interviews.services.ws_presence._open_redis_client", return_value=fake_redis):
        store_pending_audio(
            str(iv.id), "pb_exact_1", _make_wav_bytes(300), turn_number=2,
            question_id=q2.id, ai_text="Exact Q", candidate_entry_id=entry.id,
        )

    path = f"/meetstream/control/{iv.id}/{iv.meetstream_webhook_token}/"
    with override_settings(CHANNEL_LAYERS=_IN_MEMORY_CHANNEL_LAYER), \
         patch("interviews.services.ws_presence._open_redis_client", return_value=fake_redis):
        comm = WebsocketCommunicator(application, path)
        ok, _ = await comm.connect()
        assert ok is True
        bridge = MeetStreamBridgeManager.get_bridge(str(iv.id))
        await bridge.stream_audio_chunks(["AAAA"], chunk_durations=[0.01], playback_id="pb_exact_1", turn_number=2)
        await bridge.stream_audio_chunks(["BBBB"], chunk_durations=[0.01], playback_id="pb_exact_2", turn_number=3)

        # D. Unknown playback_id must NOT fall back to active or last playback
        await comm.send_json_to({"command": "sendaudio", "bot_id": iv.meetstream_bot_id, "playback_id": "pb_unknown_999", "status": "sent"})
        for _ in range(20):
            if await InterviewEvent.objects.filter(interview=iv, event_type="audio_transport_ack_uncorrelated").acount() == 1:
                break
            await asyncio.sleep(0.02)
        assert await InterviewEvent.objects.filter(interview=iv, event_type="audio_delivery_acknowledged").acount() == 0

        # C & E. Exact retained playback_id acknowledges only matching playback; duplicate ACK is idempotent
        await comm.send_json_to({"command": "sendaudio", "bot_id": iv.meetstream_bot_id, "playback_id": "pb_exact_1", "status": "sent"})
        await comm.send_json_to({"command": "sendaudio", "bot_id": iv.meetstream_bot_id, "playback_id": "pb_exact_1", "status": "sent"})
        for _ in range(20):
            if await InterviewEvent.objects.filter(interview=iv, event_type="audio_delivery_acknowledged").acount() == 1:
                break
            await asyncio.sleep(0.02)

        assert await InterviewEvent.objects.filter(interview=iv, event_type="audio_delivery_acknowledged").acount() == 1
        assert bridge._recent_playbacks["pb_exact_1"]["ack_count"] == 2
        assert bridge._recent_playbacks["pb_exact_1"]["acked_sent"] is True
        assert bridge._recent_playbacks["pb_exact_2"]["acked_sent"] is False
        rec = get_pending_audio_record(str(iv.id), "pb_exact_1")
        assert rec["acknowledged_at"] is not None
        await comm.disconnect()


@pytest.mark.asyncio
async def test_phase2_2_f_and_g_bounded_retention_and_disconnect_cleanup():
    from asgiref.sync import sync_to_async
    from channels.testing import WebsocketCommunicator
    from django.test import override_settings
    from config.asgi import application
    from interviews.services.ws_presence import get_presence_key

    MeetStreamBridgeManager.clear_all()
    fake_redis = _FakeRedis()
    iv, _, _, _ = await sync_to_async(_create_live_interview)("p22_bound")
    path = f"/meetstream/control/{iv.id}/{iv.meetstream_webhook_token}/"

    with override_settings(CHANNEL_LAYERS=_IN_MEMORY_CHANNEL_LAYER), \
         patch("interviews.services.ws_presence._open_redis_client", return_value=fake_redis):
        comm = WebsocketCommunicator(application, path)
        ok, _ = await comm.connect()
        assert ok is True
        bridge = MeetStreamBridgeManager.get_bridge(str(iv.id))

        # Register active playback first, then add 22 completed playbacks to trigger eviction
        bridge._active_playback_id = "pb_active_keep"
        bridge._register_playback_tracker("pb_active_keep", 1)
        for idx in range(22):
            bridge._register_playback_tracker(f"pb_old_{idx}", idx + 2)

        assert len(bridge._recent_playbacks) == 20
        assert "pb_active_keep" in bridge._recent_playbacks, "Active playback must never be evicted"
        assert "pb_old_0" not in bridge._recent_playbacks, "Oldest completed playback should be evicted"

        # Evicted playback ID must be treated as uncorrelated
        await comm.send_json_to({"command": "sendaudio", "bot_id": iv.meetstream_bot_id, "playback_id": "pb_old_0", "status": "sent"})
        for _ in range(20):
            if await InterviewEvent.objects.filter(interview=iv, event_type="audio_transport_ack_uncorrelated").acount() == 1:
                break
            await asyncio.sleep(0.02)
        assert await InterviewEvent.objects.filter(interview=iv, event_type="audio_delivery_acknowledged").acount() == 0

        # G. Disconnect clears tracker, Redis presence, and bridge registration
        await comm.disconnect()
        assert len(bridge._recent_playbacks) == 0
        assert fake_redis.get(get_presence_key(str(iv.id))) is None
        assert MeetStreamBridgeManager.get_bridge(str(iv.id)) is None
