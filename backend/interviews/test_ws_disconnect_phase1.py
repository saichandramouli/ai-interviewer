import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from django.conf import settings
from django.contrib.auth import get_user_model
from django.utils import timezone

from candidates.models import Candidate
from interviews.consumers import MeetStreamBridgeManager, MeetStreamControlConsumer
from interviews.models import Interview, InterviewEvent
from jobs.models import Job

User = get_user_model()

pytestmark = pytest.mark.django_db(transaction=True)


def _make_ws_interview(suffix="ws1"):
    recruiter = User.objects.create_user(
        email=f"rec_ws_{suffix}@example.com",
        password="TestPassword123!",
    )
    candidate = Candidate.objects.create(
        full_name=f"WS Candidate {suffix}",
        email=f"cand_ws_{suffix}@example.com",
        consent_status=Candidate.CONSENT_GRANTED,
        consent_recorded_at=timezone.now(),
        consent_method="Candidate Web Portal Consent Form (MeetStream)",
        created_by=recruiter,
    )
    job = Job.objects.create(
        title="Python Backend Developer",
        description="Python and Django",
        created_by=recruiter,
    )
    interview = Interview.objects.create(
        candidate=candidate,
        job=job,
        created_by=recruiter,
        status=Interview.STATUS_IN_PROGRESS,
        bot_status="in_call",
        meetstream_bot_id=f"bot_{suffix}",
        meetstream_webhook_token=f"tok_{suffix}",
        created_at=timezone.now(),
    )
    return interview


def _build_connected_consumer(interview_id: str, bot_id: str, connection_id: str) -> MeetStreamControlConsumer:
    consumer = MeetStreamControlConsumer()
    consumer.interview_id = interview_id
    consumer.bot_id = bot_id
    consumer._connection_id = connection_id
    consumer.channel_name = f"test_channel_{connection_id}"
    consumer.group_name = f"meetstream_bridge_{interview_id}"
    consumer.channel_layer = MagicMock()
    consumer.channel_layer.group_discard = AsyncMock()
    now = time.time()
    consumer._connected_at_epoch = now - 12.5
    consumer._last_activity_epoch = now - 3.2
    MeetStreamBridgeManager.register(interview_id, bot_id, consumer)
    return consumer


@pytest.mark.asyncio
async def test_normal_disconnect_1000_persists_interview_event():
    MeetStreamBridgeManager.clear_all()
    interview = await _async_create_interview("norm1000")
    consumer = _build_connected_consumer(str(interview.id), interview.meetstream_bot_id, "conn_norm_1")

    with patch("interviews.consumers.remove_ws_presence_if_owner", return_value=True):
        await consumer.disconnect(1000)

    evt = await InterviewEvent.objects.filter(
        interview=interview, event_type="meetstream_ws_disconnected"
    ).afirst()
    assert evt is not None
    assert evt.processing_status == InterviewEvent.STATUS_PROCESSED
    assert evt.error_message == ""
    assert evt.payload["close_code"] == 1000
    assert evt.payload["is_normal_close"] is True
    assert evt.payload["bot_id"] == interview.meetstream_bot_id
    assert evt.payload["connection_id"] == "conn_norm_1"
    assert evt.payload["connection_duration_seconds"] >= 12.0
    assert evt.payload["last_activity_at"] is not None
    assert evt.payload["last_activity_age_seconds"] >= 3.0


@pytest.mark.asyncio
async def test_abnormal_disconnect_1006_persists_failed_interview_event():
    MeetStreamBridgeManager.clear_all()
    interview = await _async_create_interview("abn1006")
    consumer = _build_connected_consumer(str(interview.id), interview.meetstream_bot_id, "conn_abn_1")

    with patch("interviews.consumers.remove_ws_presence_if_owner", return_value=True):
        await consumer.disconnect(1006)

    evt = await InterviewEvent.objects.filter(
        interview=interview, event_type="meetstream_ws_disconnected"
    ).afirst()
    assert evt is not None
    assert evt.processing_status == InterviewEvent.STATUS_FAILED
    assert evt.error_message == "websocket_closed_1006"
    assert evt.payload["close_code"] == 1006
    assert evt.payload["is_normal_close"] is False
    assert evt.payload["bot_id"] == interview.meetstream_bot_id


@pytest.mark.asyncio
async def test_stale_consumer_disconnect_cannot_unregister_newer_active_bridge():
    MeetStreamBridgeManager.clear_all()
    interview = await _async_create_interview("stale_guard")
    iv_id = str(interview.id)

    old_consumer = _build_connected_consumer(iv_id, interview.meetstream_bot_id, "conn_old")
    new_consumer = _build_connected_consumer(iv_id, interview.meetstream_bot_id, "conn_new")
    assert MeetStreamBridgeManager.get_bridge(iv_id) is new_consumer

    with patch("interviews.consumers.remove_ws_presence_if_owner", return_value=False) as mock_rm:
        await old_consumer.disconnect(1006)

    mock_rm.assert_called_once_with(iv_id, "conn_old")
    assert MeetStreamBridgeManager.get_bridge(iv_id) is new_consumer
    assert await InterviewEvent.objects.filter(
        interview=interview, event_type="meetstream_ws_disconnected"
    ).acount() == 1


def test_persistent_logging_config_for_daphne_and_celery():
    logging_cfg = settings.LOGGING
    assert logging_cfg["disable_existing_loggers"] is False
    assert settings.CELERY_WORKER_HIJACK_ROOT_LOGGER is False
    assert "daphne_file" in logging_cfg["handlers"]
    assert "celery_file" in logging_cfg["handlers"]
    assert logging_cfg["handlers"]["daphne_file"]["filename"].endswith("daphne.log")
    assert logging_cfg["handlers"]["celery_file"]["filename"].endswith("celery.log")
    assert "daphne" in logging_cfg["loggers"]
    assert "celery" in logging_cfg["loggers"]


async def _async_create_interview(suffix: str) -> Interview:
    from asgiref.sync import sync_to_async
    return await sync_to_async(_make_ws_interview)(suffix)
