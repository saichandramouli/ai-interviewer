import uuid
from unittest.mock import patch

import pytest
from channels.testing import WebsocketCommunicator
from django.test import override_settings
from django.utils import timezone

from candidates.models import Candidate
from config.asgi import application, django_asgi_app, get_ws_allowed_origins
from interviews.models import Interview
from jobs.models import Job
from django.contrib.auth import get_user_model

User = get_user_model()

pytestmark = pytest.mark.django_db


def _make_ws_interview(suffix="1"):
    recruiter = User.objects.create_user(
        email=f"recruiter_ws_{suffix}@example.com",
        password="TestPassword123!",
    )
    candidate = Candidate.objects.create(
        full_name=f"WS Candidate {suffix}",
        email=f"cand_ws_{suffix}@example.com",
        consent_status=Candidate.CONSENT_GRANTED,
        consent_recorded_at=timezone.now(),
        created_by=recruiter,
    )
    job = Job.objects.create(
        title="Backend Engineer",
        description="Python/Django",
        created_by=recruiter,
    )
    token = f"tok_ws_test_{suffix}_{uuid.uuid4().hex[:8]}"
    interview = Interview.objects.create(
        candidate=candidate,
        job=job,
        created_by=recruiter,
        status=Interview.STATUS_SCHEDULED,
        bot_status="calling",
        meetstream_webhook_token=token,
    )
    return interview, token


def test_http_application_routing_unchanged():
    assert application.application_mapping["http"] is django_asgi_app


def test_allowlist_contains_exact_origins_and_no_wildcards():
    with override_settings(
        WS_ALLOWED_ORIGINS=["http://127.0.0.1:8001", "http://localhost:5173", "*"],
        PUBLIC_BASE_URL="https://overjoyful-faustino-scytheless.ngrok-free.dev",
    ), patch.dict("os.environ", {"PUBLIC_BASE_URL": "https://overjoyful-faustino-scytheless.ngrok-free.dev"}):
        origins = get_ws_allowed_origins()
    assert "http://127.0.0.1:8001" in origins
    assert "http://localhost:5173" in origins
    assert "https://overjoyful-faustino-scytheless.ngrok-free.dev" in origins
    assert all("*" not in o for o in origins)


@pytest.mark.asyncio
async def test_permitted_local_and_ngrok_origins_reach_consumer_and_validate_token():
    from asgiref.sync import sync_to_async

    interview, token = await sync_to_async(_make_ws_interview)("ok")
    path = f"/meetstream/control/{interview.id}/{token}/"

    with override_settings(
        WS_ALLOWED_ORIGINS=["http://127.0.0.1:8001", "http://localhost:5173"],
    ), patch.dict("os.environ", {"PUBLIC_BASE_URL": "https://overjoyful-faustino-scytheless.ngrok-free.dev"}), \
         patch("interviews.consumers.register_ws_presence", return_value=True), \
         patch("interviews.consumers.remove_ws_presence_if_owner", return_value=True):

        # 1. Permitted local Origin accepted
        comm_local = WebsocketCommunicator(
            application,
            path,
            headers=[(b"origin", b"http://127.0.0.1:8001")],
        )
        connected_local, _ = await comm_local.connect()
        assert connected_local is True
        await comm_local.disconnect()

        # 2. Permitted configured ngrok Origin accepted
        comm_ngrok = WebsocketCommunicator(
            application,
            path,
            headers=[(b"origin", b"https://overjoyful-faustino-scytheless.ngrok-free.dev")],
        )
        connected_ngrok, _ = await comm_ngrok.connect()
        assert connected_ngrok is True
        await comm_ngrok.disconnect()

        # 3. Invalid interview token still rejected even with permitted Origin
        bad_path = f"/meetstream/control/{interview.id}/wrong_token_value/"
        comm_bad_tok = WebsocketCommunicator(
            application,
            bad_path,
            headers=[(b"origin", b"http://127.0.0.1:8001")],
        )
        connected_bad_tok, _ = await comm_bad_tok.connect()
        assert connected_bad_tok is False


@pytest.mark.asyncio
async def test_unrelated_and_untrusted_https_origins_are_rejected():
    from asgiref.sync import sync_to_async

    interview, token = await sync_to_async(_make_ws_interview)("rej")
    path = f"/meetstream/control/{interview.id}/{token}/"

    with override_settings(
        WS_ALLOWED_ORIGINS=["http://127.0.0.1:8001", "http://localhost:5173"],
    ), patch.dict("os.environ", {"PUBLIC_BASE_URL": "https://overjoyful-faustino-scytheless.ngrok-free.dev"}):
        # Unrelated Origin rejected
        comm_evil = WebsocketCommunicator(
            application,
            path,
            headers=[(b"origin", b"https://evil.example.com")],
        )
        connected_evil, _ = await comm_evil.connect()
        assert connected_evil is False

        # Untrusted ngrok subdomain Origin rejected (no *.ngrok-free.dev wildcard)
        comm_other_ngrok = WebsocketCommunicator(
            application,
            path,
            headers=[(b"origin", b"https://untrusted-tunnel.ngrok-free.dev")],
        )
        connected_other, _ = await comm_other_ngrok.connect()
        assert connected_other is False


@pytest.mark.asyncio
async def test_missing_origin_policy_explicit_and_strict_when_disabled_or_non_control_path():
    from asgiref.sync import sync_to_async

    interview, token = await sync_to_async(_make_ws_interview)("miss")
    path = f"/meetstream/control/{interview.id}/{token}/"

    # 1. Missing Origin allowed on token-authenticated control path when MEETSTREAM_WS_ALLOW_MISSING_ORIGIN=True
    with override_settings(MEETSTREAM_WS_ALLOW_MISSING_ORIGIN=True), \
         patch("interviews.consumers.register_ws_presence", return_value=True), \
         patch("interviews.consumers.remove_ws_presence_if_owner", return_value=True):
        comm_allowed = WebsocketCommunicator(application, path)
        connected_allowed, _ = await comm_allowed.connect()
        assert connected_allowed is True
        await comm_allowed.disconnect()

    # 2. Missing Origin rejected when MEETSTREAM_WS_ALLOW_MISSING_ORIGIN=False
    with override_settings(MEETSTREAM_WS_ALLOW_MISSING_ORIGIN=False):
        comm_denied = WebsocketCommunicator(application, path)
        connected_denied, _ = await comm_denied.connect()
        assert connected_denied is False

    # 3. Missing Origin rejected on non-control paths even when MEETSTREAM_WS_ALLOW_MISSING_ORIGIN=True
    with override_settings(MEETSTREAM_WS_ALLOW_MISSING_ORIGIN=True):
        comm_other_path = WebsocketCommunicator(application, "/ws/other/endpoint/")
        connected_other_path, _ = await comm_other_path.connect()
        assert connected_other_path is False
