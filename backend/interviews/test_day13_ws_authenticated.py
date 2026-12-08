import secrets
import uuid
from unittest.mock import patch

import pytest
from asgiref.sync import sync_to_async
from channels.layers import get_channel_layer
from channels.testing import WebsocketCommunicator
from django.contrib.auth import get_user_model
from django.db import connection
from django.test import override_settings
from django.utils import timezone

from candidates.models import Candidate
from config.asgi import application
from interviews.consumers import MeetStreamBridgeManager, MeetStreamControlConsumer
from interviews.models import Interview, InterviewEvent, TranscriptEntry
from jobs.models import Job

User = get_user_model()

pytestmark = pytest.mark.django_db

_IN_MEMORY_CHANNEL_LAYER = {
    "default": {
        "BACKEND": "channels.layers.InMemoryChannelLayer",
    }
}


def _create_isolated_ws_fixture(suffix="1"):
    recruiter = User.objects.create_user(
        email=f"recruiter_auth_ws_{suffix}@example.com",
        password="TestPassword123!",
    )
    candidate = Candidate.objects.create(
        full_name=f"Auth WS Candidate {suffix}",
        email=f"cand_auth_ws_{suffix}@example.com",
        consent_status=Candidate.CONSENT_GRANTED,
        consent_recorded_at=timezone.now(),
        created_by=recruiter,
    )
    job = Job.objects.create(
        title="Backend Engineer",
        description="Python and Django",
        created_by=recruiter,
    )
    token = secrets.token_urlsafe(24)
    interview = Interview.objects.create(
        candidate=candidate,
        job=job,
        created_by=recruiter,
        status=Interview.STATUS_SCHEDULED,
        bot_status="calling",
        meetstream_webhook_token=token,
    )
    return interview, token


@pytest.mark.asyncio
async def test_authenticated_ws_connection_lifecycle_side_effects_and_cleanup():
    assert connection.settings_dict["NAME"].startswith("test_")
    MeetStreamBridgeManager.clear_all()

    interview, token = await sync_to_async(_create_isolated_ws_fixture)("ok")
    path = f"/meetstream/control/{interview.id}/{token}/"
    group_name = f"meetstream_bridge_{interview.id}"

    with override_settings(
        CHANNEL_LAYERS=_IN_MEMORY_CHANNEL_LAYER,
        WS_ALLOWED_ORIGINS=["http://127.0.0.1:8001", "http://localhost:5173"],
    ), patch("interviews.consumers.register_ws_presence", return_value=True) as mock_reg, \
         patch("interviews.consumers.refresh_ws_presence", return_value=True), \
         patch("interviews.consumers.remove_ws_presence_if_owner", return_value=True) as mock_rm, \
         patch("interviews.tasks.trigger_initial_ai_greeting.delay") as mock_greet, \
         patch("interviews.services.dialogue_service.NemotronDialogueService.generate_dialogue_turn") as mock_llm, \
         patch("integrations.speech.factory.SpeechProviderFactory.get_tts_provider") as mock_tts, \
         patch("integrations.meetstream.client.MeetStreamClient") as mock_ms_client:

        communicator = WebsocketCommunicator(
            application,
            path,
            headers=[(b"origin", b"http://127.0.0.1:8001")],
        )
        connected, _ = await communicator.connect()
        assert connected is True

        # 1. Channels group joined
        channel_layer = get_channel_layer()
        assert group_name in channel_layer.groups
        assert len(channel_layer.groups[group_name]) == 1

        # 2. Redis presence registered & in-memory bridge active with running heartbeat task
        mock_reg.assert_called_once()
        assert mock_reg.call_args[0][0] == str(interview.id)
        bridge = MeetStreamBridgeManager.get_bridge(str(interview.id))
        assert bridge is not None
        hb_task = bridge._heartbeat_task
        assert hb_task is not None
        assert hb_task.done() is False

        # 3. No DB mutations, events, transcripts, greeting, AI/TTS, or MeetStream calls
        await sync_to_async(interview.refresh_from_db)()
        assert interview.status == Interview.STATUS_SCHEDULED
        assert interview.bot_status == "calling"
        assert await sync_to_async(InterviewEvent.objects.filter(interview=interview).count)() == 0
        assert await sync_to_async(TranscriptEntry.objects.filter(interview=interview).count)() == 0
        mock_greet.assert_not_called()
        mock_llm.assert_not_called()
        mock_tts.assert_not_called()
        mock_ms_client.assert_not_called()

        # 4. Disconnect & verify full cleanup
        await communicator.disconnect()
        mock_rm.assert_called_once_with(str(interview.id), bridge._connection_id)
        assert MeetStreamBridgeManager.get_bridge(str(interview.id)) is None
        assert group_name not in channel_layer.groups
        assert hb_task.done() is True


@pytest.mark.asyncio
async def test_negative_auth_and_origin_validation_on_control_websocket():
    MeetStreamBridgeManager.clear_all()
    interview, token = await sync_to_async(_create_isolated_ws_fixture)("neg")

    with override_settings(
        CHANNEL_LAYERS=_IN_MEMORY_CHANNEL_LAYER,
        WS_ALLOWED_ORIGINS=["http://127.0.0.1:8001"],
    ), patch("interviews.consumers.register_ws_presence", return_value=True), \
         patch("interviews.consumers.remove_ws_presence_if_owner", return_value=True):

        # 1. Incorrect token rejected by real token verification
        comm_wrong_tok = WebsocketCommunicator(
            application,
            f"/meetstream/control/{interview.id}/{secrets.token_urlsafe(24)}/",
            headers=[(b"origin", b"http://127.0.0.1:8001")],
        )
        connected_wrong, _ = await comm_wrong_tok.connect()
        assert connected_wrong is False

        # 2. Missing token rejected by URL routing (does not connect)
        comm_missing_tok = WebsocketCommunicator(
            application,
            f"/meetstream/control/{interview.id}/",
            headers=[(b"origin", b"http://127.0.0.1:8001")],
        )
        with pytest.raises(ValueError, match="No route found"):
            await comm_missing_tok.connect()

        # 3. Nonexistent interview ID rejected
        comm_missing_iv = WebsocketCommunicator(
            application,
            f"/meetstream/control/{uuid.uuid4()}/{token}/",
            headers=[(b"origin", b"http://127.0.0.1:8001")],
        )
        connected_missing_iv, _ = await comm_missing_iv.connect()
        assert connected_missing_iv is False

        # 4. Untrusted Origin rejected BEFORE consumer authentication runs
        with patch.object(
            MeetStreamControlConsumer,
            "_get_interview",
            wraps=MeetStreamControlConsumer._get_interview,
        ) as spy_get_iv:
            comm_bad_origin = WebsocketCommunicator(
                application,
                f"/meetstream/control/{interview.id}/{token}/",
                headers=[(b"origin", b"https://evil.example.com")],
            )
            connected_bad_origin, _ = await comm_bad_origin.connect()
            assert connected_bad_origin is False
            spy_get_iv.assert_not_called()

        # 5. Valid token with allowed Origin accepted
        comm_valid = WebsocketCommunicator(
            application,
            f"/meetstream/control/{interview.id}/{token}/",
            headers=[(b"origin", b"http://127.0.0.1:8001")],
        )
        connected_valid, _ = await comm_valid.connect()
        assert connected_valid is True
        await comm_valid.disconnect()
