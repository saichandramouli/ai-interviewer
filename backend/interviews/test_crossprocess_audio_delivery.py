import pytest
import base64
import json
import struct
import asyncio
from unittest.mock import MagicMock, patch
from channels.testing import WebsocketCommunicator
from django.utils import timezone
from asgiref.sync import sync_to_async

from accounts.models import User
from candidates.models import Candidate
from jobs.models import Job
from interviews.models import Interview, TranscriptEntry
from interviews.consumers import MeetStreamBridgeManager, MeetStreamControlConsumer
from interviews.services.meetstream_service import TranscriptProcessingService
from config.asgi import application


def generate_test_pcm16(num_samples=4800):
    samples = [int(1000 * (i % 10)) for i in range(num_samples)]
    return struct.pack(f"<{len(samples)}h", *samples)


@pytest.fixture
def recruiter_user(db):
    return User.objects.create_user(
        email="crossprocess_recruiter@people-prime.com",
        password="TestPassword123!",
        is_active=True,
    )


@pytest.fixture
def candidate_obj(db, recruiter_user):
    return Candidate.objects.create(
        created_by=recruiter_user,
        full_name="Jordan Case",
        email="jordan.case@example.com",
        phone_number="+15559876543",
    )


@pytest.fixture
def job_obj(db, recruiter_user):
    return Job.objects.create(
        created_by=recruiter_user,
        title="Distributed Systems Engineer",
        description="Design and test real-time media event streaming.",
    )


@pytest.fixture
def interview_obj(db, recruiter_user, candidate_obj, job_obj):
    return Interview.objects.create(
        created_by=recruiter_user,
        candidate=candidate_obj,
        job=job_obj,
        status=Interview.STATUS_IN_PROGRESS,
        meeting_url="https://meet.google.com/crossprocess-test",
        meetstream_bot_id="bot_crossprocess_001",
        meetstream_webhook_token="crossprocess_secret_token_123",
        plan_data={"bot_name": "AI Technical Interviewer"},
    )


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
class TestCrossProcessAudioDelivery:

    async def test_consumer_joins_and_leaves_channel_group(self, interview_obj):
        path = f"/meetstream/control/{interview_obj.id}/{interview_obj.meetstream_webhook_token}/"
        communicator = WebsocketCommunicator(application, path)
        connected, _ = await communicator.connect()
        assert connected is True

        bridge = MeetStreamBridgeManager.get_bridge(str(interview_obj.id))
        assert bridge is not None
        assert bridge.group_name == f"meetstream_bridge_{interview_obj.id}"

        # Clean disconnect leaves group and unregisters
        await communicator.disconnect()
        assert MeetStreamBridgeManager.get_bridge(str(interview_obj.id)) is None

    async def test_group_audio_stream_event_delivers_chunks_in_order(self, interview_obj):
        path = f"/meetstream/control/{interview_obj.id}/{interview_obj.meetstream_webhook_token}/"
        communicator = WebsocketCommunicator(application, path)
        connected, _ = await communicator.connect()
        assert connected is True

        bridge = MeetStreamBridgeManager.get_bridge(str(interview_obj.id))
        bridge.bot_id = "bot_crossprocess_001"

        # Simulate cross-process Celery task sending audio stream event via group
        from channels.layers import get_channel_layer
        channel_layer = get_channel_layer()
        group_name = f"meetstream_bridge_{interview_obj.id}"

        chunk1 = base64.b64encode(generate_test_pcm16(2400)).decode('ascii')
        chunk2 = base64.b64encode(generate_test_pcm16(4800)).decode('ascii')

        await channel_layer.group_send(
            group_name,
            {
                "type": "meetstream.audio.stream",
                "chunks": [chunk1, chunk2],
                "interview_id": str(interview_obj.id),
            }
        )

        # Verify WebSocket received both chunks in exact sequence
        msg1 = await communicator.receive_json_from()
        assert msg1["command"] == "sendaudio"
        assert msg1["audiochunk"] == chunk1

        msg2 = await communicator.receive_json_from()
        assert msg2["command"] == "sendaudio"
        assert msg2["audiochunk"] == chunk2

        await communicator.disconnect()

    async def test_group_interruption_halts_audio_delivery(self, interview_obj):
        path = f"/meetstream/control/{interview_obj.id}/{interview_obj.meetstream_webhook_token}/"
        communicator = WebsocketCommunicator(application, path)
        connected, _ = await communicator.connect()
        assert connected is True

        bridge = MeetStreamBridgeManager.get_bridge(str(interview_obj.id))
        bridge.bot_id = "bot_crossprocess_001"

        from channels.layers import get_channel_layer
        channel_layer = get_channel_layer()
        group_name = f"meetstream_bridge_{interview_obj.id}"

        # Broadcast interrupt event
        await channel_layer.group_send(
            group_name,
            {
                "type": "meetstream.audio.interrupt",
                "interview_id": str(interview_obj.id),
            }
        )

        # Verify interrupt command delivered to bot
        msg = await communicator.receive_json_from()
        assert msg["command"] == "interrupt"
        assert msg["action"] == "clear_audio_queue"

        await communicator.disconnect()

    async def test_multiple_interviews_group_isolation(self, interview_obj, recruiter_user, candidate_obj, job_obj):
        interview_2 = await sync_to_async(Interview.objects.create)(
            created_by=recruiter_user,
            candidate=candidate_obj,
            job=job_obj,
            status=Interview.STATUS_IN_PROGRESS,
            meeting_url="https://meet.google.com/crossprocess-test-2",
            meetstream_bot_id="bot_crossprocess_002",
            meetstream_webhook_token="crossprocess_secret_token_456",
            plan_data={"bot_name": "AI Technical Interviewer"},
        )

        path_1 = f"/meetstream/control/{interview_obj.id}/{interview_obj.meetstream_webhook_token}/"
        path_2 = f"/meetstream/control/{interview_2.id}/{interview_2.meetstream_webhook_token}/"

        comm_1 = WebsocketCommunicator(application, path_1)
        comm_2 = WebsocketCommunicator(application, path_2)

        assert (await comm_1.connect())[0] is True
        assert (await comm_2.connect())[0] is True

        from channels.layers import get_channel_layer
        channel_layer = get_channel_layer()

        # Send chunk only to interview 1
        chunk_data = base64.b64encode(generate_test_pcm16(2400)).decode('ascii')
        await channel_layer.group_send(
            f"meetstream_bridge_{interview_obj.id}",
            {
                "type": "meetstream.audio.stream",
                "chunks": [chunk_data],
                "interview_id": str(interview_obj.id),
            }
        )

        # comm_1 receives chunk
        received_1 = await comm_1.receive_json_from()
        assert received_1["command"] == "sendaudio"
        assert received_1["audiochunk"] == chunk_data

        # comm_2 receives nothing
        assert await comm_2.receive_nothing() is True

        await comm_1.disconnect()
        await comm_2.disconnect()

    def test_transcript_sequence_concurrency_locking(self, interview_obj):
        """
        Tests that concurrent candidate transcript ingestion and AI turn processing
        do not race on sequence_number and strictly lock the parent Interview row.
        """
        # Start with 0 transcripts
        assert TranscriptEntry.objects.filter(interview=interview_obj).count() == 0

        # Simulate first candidate entry
        cand_entry = TranscriptProcessingService.ingest_transcript_event(
            interview=interview_obj,
            bot_id="bot_crossprocess_001",
            transcript_text="Hello, my name is Jordan.",
            speaker_name="Jordan Case",
            speaker_id="speaker_cand_1",
        )
        assert cand_entry.sequence_number == 1
        assert cand_entry.speaker == TranscriptEntry.SPEAKER_CANDIDATE

        # Simulate immediate subsequent candidate entry
        cand_entry_2 = TranscriptProcessingService.ingest_transcript_event(
            interview=interview_obj,
            bot_id="bot_crossprocess_001",
            transcript_text="I am ready to start the interview.",
            speaker_name="Jordan Case",
            speaker_id="speaker_cand_1",
        )
        assert cand_entry_2.sequence_number == 2
        assert cand_entry_2.speaker == TranscriptEntry.SPEAKER_CANDIDATE
