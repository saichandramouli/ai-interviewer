import asyncio
import json
import time
import uuid
from functools import partial
from urllib.parse import urlparse

import redis
import websockets
from channels.testing import ChannelsLiveServerTestCase
from daphne.testing import DaphneProcess
from django.conf import settings
from django.db import connection

from accounts.models import User
from candidates.models import Candidate
from interviews.models import Interview, InterviewEvent
from interviews.services.ws_presence import get_presence_key, parse_presence_value
from jobs.models import Job


def _assert_redis_db_15(url_value: str, label: str) -> None:
    parsed = urlparse(url_value)
    db_index = parsed.path.lstrip("/")
    assert db_index == "15", f"{label} must target Redis DB 15, got {db_index!r}"


class TestLiveDaphneTcpWebSocket(ChannelsLiveServerTestCase):
    """
    Isolated real TCP WebSocket integration test against a temporary Daphne
    process on 127.0.0.1:8015, using pytest-django's test DB and Memurai DB 15.
    """

    host = "127.0.0.1"
    serve_static = False
    ProtocolServerProcess = partial(DaphneProcess, port=8015)

    def test_real_tcp_ws_handshake_ready_ack_and_ownership_safe_presence_cleanup(self):
        # 1. Verify isolated test database before creating any records
        active_db_name = connection.settings_dict["NAME"]
        assert active_db_name.startswith("test_"), (
            f"Refusing to run against non-test database: {active_db_name!r}"
        )
        assert settings.DATABASES["default"]["NAME"].startswith("test_")

        # 2. Verify Memurai DB 15 for both direct Redis and Channels Redis
        _assert_redis_db_15(settings.REDIS_URL, "settings.REDIS_URL")
        channel_host_addr = settings.CHANNEL_LAYERS["default"]["CONFIG"]["hosts"][0]["address"]
        _assert_redis_db_15(channel_host_addr, "CHANNEL_LAYERS host address")
        assert settings.CELERY_TASK_ALWAYS_EAGER is False

        redis_client = redis.Redis.from_url(
            settings.REDIS_URL,
            socket_connect_timeout=2.0,
            socket_timeout=2.0,
        )
        assert redis_client.connection_pool.connection_kwargs.get("db") == 15

        # 3. Verify temporary Daphne TCP server bound to 127.0.0.1:8015
        assert self.live_server_ws_url == "ws://127.0.0.1:8015"

        # 4. Create synthetic, disposable, non-admitted Interview in test DB
        suffix = uuid.uuid4().hex[:8]
        user = User.objects.create_user(
            email=f"tcp_ws_recruiter_{suffix}@example.com",
            password=f"TmpPass_{uuid.uuid4().hex[:12]}!",
            is_active=True,
        )
        candidate = Candidate.objects.create(
            created_by=user,
            full_name="Synthetic TCP Candidate",
            email=f"tcp_ws_cand_{suffix}@example.com",
        )
        job = Job.objects.create(
            created_by=user,
            title="Synthetic TCP Role",
            description="Isolated TCP WebSocket verification.",
        )
        bot_id = f"bot_tcp_test_{suffix}"
        webhook_token = f"tok_tcp_test_{uuid.uuid4().hex[:16]}"
        interview = Interview.objects.create(
            created_by=user,
            candidate=candidate,
            job=job,
            status=Interview.STATUS_SCHEDULED,
            bot_status="idle",
            meeting_url="https://meet.google.com/abc-defg-hij",
            meetstream_bot_id=bot_id,
            meetstream_webhook_token=webhook_token,
            plan_data={"bot_name": "AI Technical Interviewer"},
        )

        presence_key = get_presence_key(str(interview.id))
        ws_url = f"{self.live_server_ws_url}/meetstream/control/{interview.id}/{webhook_token}/"

        async def _exercise_tcp_ws():
            # Connection 1: authenticate, register presence, complete ready/ready_ack
            async with websockets.connect(ws_url, open_timeout=5.0, close_timeout=5.0) as ws1:
                raw_1 = redis_client.get(presence_key)
                assert raw_1 is not None, "Expected Redis presence key in DB 15 after connect"
                parsed_1 = parse_presence_value(raw_1)
                assert parsed_1 is not None
                assert parsed_1["interview_id"] == str(interview.id)
                conn_id_1 = parsed_1["connection_id"]

                await asyncio.wait_for(
                    ws1.send(json.dumps({"type": "ready", "bot_id": bot_id})),
                    timeout=5.0,
                )
                ack_raw = await asyncio.wait_for(ws1.recv(), timeout=5.0)
                ack = json.loads(ack_raw)
                assert ack["type"] == "ready_ack"
                assert ack["status"] == "ready"
                assert ack["interview_id"] == str(interview.id)
                assert ack["bot_id"] == bot_id

                # Connection 2: supersede presence ownership, then close ws1 with code 1000
                ws2 = await websockets.connect(ws_url, open_timeout=5.0, close_timeout=5.0)
                try:
                    raw_2 = redis_client.get(presence_key)
                    assert raw_2 is not None
                    parsed_2 = parse_presence_value(raw_2)
                    assert parsed_2 is not None
                    conn_id_2 = parsed_2["connection_id"]
                    assert conn_id_2 != conn_id_1

                    # Closing stale ws1 must NOT delete ws2's presence key
                    await asyncio.wait_for(ws1.close(code=1000), timeout=5.0)
                    await asyncio.sleep(0.2)
                    raw_after_stale_close = redis_client.get(presence_key)
                    assert raw_after_stale_close is not None
                    assert parse_presence_value(raw_after_stale_close)["connection_id"] == conn_id_2
                finally:
                    await asyncio.wait_for(ws2.close(code=1000), timeout=5.0)

        try:
            asyncio.run(_exercise_tcp_ws())

            # Wait up to 3s for ws2's clean disconnect to delete presence key in DB 15
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                if redis_client.get(presence_key) is None:
                    break
                time.sleep(0.05)
            assert redis_client.get(presence_key) is None, (
                "Expected ownership-safe disconnect to remove presence key from DB 15"
            )

            # Confirm transport-ready recorded without triggering greeting/playback
            assert InterviewEvent.objects.filter(
                interview=interview,
                event_type="meetstream_ws_transport_ready",
            ).exists()
            assert not InterviewEvent.objects.filter(
                interview=interview,
                event_type__in=("greeting_dispatched", "audio_playback_started"),
            ).exists()
        finally:
            try:
                redis_client.delete(presence_key)
            finally:
                redis_client.close()
