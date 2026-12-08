#!/usr/bin/env python
"""
Isolated, controlled test-dispatch mechanism for MeetStream AI Interviewer.

Modes:
- Mode A (Default): Dry-run validation only. Zero external requests, zero DB mutations.
- Mode B (--live): Explicit live bot dispatch. Requires affirmative interactive confirmation (or --confirm-yes),
                   performs strict validations, and dispatches exactly one MeetStream bot.
"""
import os
import sys
import re
import uuid
import secrets
import argparse
import ipaddress
from urllib.parse import urlparse
from typing import Dict, Any, Tuple, Optional

# Setup Django environment
backend_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if backend_dir not in sys.path:
    sys.path.insert(0, backend_dir)

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")

import django
django.setup()

from django.conf import settings
from django.core.exceptions import ObjectDoesNotExist
from django.db import transaction
from candidates.models import Candidate
from interviews.models import Interview
from integrations.meetstream.client import MeetStreamClient, MeetStreamError


def validate_google_meet_url(url: str) -> Tuple[bool, str]:
    """Validates that a URL is a syntactically valid HTTPS Google Meet URL."""
    if not url or not isinstance(url, str):
        return False, "Google Meet URL is missing."
    url = url.strip()
    try:
        parsed = urlparse(url)
    except Exception:
        return False, "Malformed URL structure."

    if parsed.scheme.lower() != "https":
        return False, f"Invalid scheme '{parsed.scheme}': Google Meet URL must use HTTPS."

    host = (parsed.hostname or "").lower()
    if host != "meet.google.com":
        return False, f"Invalid domain '{host}': Must be 'meet.google.com'."

    # Google Meet code pattern: e.g. /abc-defg-hij or /lookup/...
    path = parsed.path.strip("/")
    meet_code_pattern = r"^[a-z0-9]{3,4}-[a-z0-9]{3,4}-[a-z0-9]{3,4}$"
    if not path:
        return False, "URL path is empty. Expected Google Meet room code (e.g. /abc-defg-hij)."
    if not re.match(meet_code_pattern, path) and not path.startswith("lookup/"):
        return False, f"Invalid room code format '{path}'. Expected pattern like 'abc-defg-hij'."

    return True, "Valid Google Meet URL"


_ACTIVE_BOT_STATUSES = frozenset({"calling", "in_call", "active"})


def validate_interview_obj_for_dispatch(interview: Optional[Interview]) -> Tuple[bool, str]:
    """
    Validates an already-loaded Interview instance for safe MeetStream dispatch.
    Shared by both pre-flight validation and the locked pre-API revalidation step.
    """
    if interview is None:
        return False, "Interview record is missing."

    # A. Status check: strictly require scheduled status
    if interview.status != Interview.STATUS_SCHEDULED:
        return (
            False,
            f"Interview status is '{interview.status}'; only '{Interview.STATUS_SCHEDULED}' interviews are eligible for dispatch.",
        )

    # B. Candidate & Job relationship checks
    try:
        candidate = interview.candidate
    except ObjectDoesNotExist:
        candidate = None
    if candidate is None:
        return False, "Interview has no associated candidate."

    try:
        job = interview.job
    except ObjectDoesNotExist:
        job = None
    if job is None:
        return False, "Interview has no associated job."

    # C. Candidate consent check: must be explicitly granted with recorded timestamp
    if candidate.consent_status != Candidate.CONSENT_GRANTED:
        return (
            False,
            f"Candidate consent is '{candidate.consent_status}'; granted consent is required before dispatch.",
        )
    if candidate.consent_recorded_at is None:
        return (
            False,
            "Candidate consent timestamp (consent_recorded_at) is missing; verifiable consent is required before dispatch.",
        )
    if not (candidate.consent_method or "").strip():
        return (
            False,
            "Candidate consent method (consent_method) is missing or blank; verifiable consent is required before dispatch.",
        )

    # D. Interview questions check
    if not interview.questions.exists():
        return False, "Interview has no configured questions. At least one question is required."

    # E. Interview plan check: require non-empty introduction and closing_statement
    plan_data = interview.plan_data
    if not isinstance(plan_data, dict):
        return False, "Interview plan_data is missing or invalid; introduction and closing_statement are required."

    intro = plan_data.get("introduction")
    if not isinstance(intro, str) or not intro.strip():
        return False, "Interview plan_data['introduction'] is missing or blank."

    closing = plan_data.get("closing_statement")
    if not isinstance(closing, str) or not closing.strip():
        return False, "Interview plan_data['closing_statement'] is missing or blank."

    # F. Existing bot & dispatch state checks (independent checks for bot_id and bot_status)
    if (interview.meetstream_bot_id or "").strip():
        return (
            False,
            f"Interview already has an assigned MeetStream bot ID (status={interview.bot_status}).",
        )

    norm_bot_status = (interview.bot_status or "").strip().lower()
    if norm_bot_status in _ACTIVE_BOT_STATUSES:
        return (
            False,
            f"Interview already has an active dispatch in progress (bot_status='{interview.bot_status}').",
        )

    return True, "Interview is eligible for dispatch."


def validate_interview_for_dispatch(interview_id: str) -> Tuple[bool, Optional[Interview], str]:
    """Validates that the interview exists and meets all live-dispatch safety requirements."""
    try:
        uuid_obj = uuid.UUID(str(interview_id))
    except Exception:
        return False, None, f"Invalid interview UUID: '{interview_id}'"

    try:
        interview = Interview.objects.select_related("candidate", "job").get(id=uuid_obj)
    except Interview.DoesNotExist:
        return False, None, f"Interview '{interview_id}' not found."

    ok, msg = validate_interview_obj_for_dispatch(interview)
    return ok, interview, msg


def validate_configuration(public_base_url: str) -> Tuple[bool, Dict[str, Any], str]:
    """Validates required MeetStream and NVIDIA configurations without exposing secrets."""
    errors = []

    meetstream_api_key = getattr(settings, "MEETSTREAM_API_KEY", "") or os.getenv("MEETSTREAM_API_KEY", "")
    if not meetstream_api_key or not meetstream_api_key.strip():
        errors.append("MEETSTREAM_API_KEY is not configured.")

    nvidia_api_key = getattr(settings, "NVIDIA_API_KEY", "") or os.getenv("NVIDIA_API_KEY", "")
    if not nvidia_api_key or not nvidia_api_key.strip():
        errors.append("NVIDIA_API_KEY is not configured.")

    # Validate public ingress base URL (must be a non-local public HTTPS URL)
    if not public_base_url or not isinstance(public_base_url, str) or not public_base_url.strip():
        errors.append("Public ingress URL (--public-base-url or PUBLIC_BASE_URL) is required for MeetStream webhook/WebSocket delivery.")
    else:
        try:
            parsed = urlparse(public_base_url.strip())
            scheme = (parsed.scheme or "").lower()
            host = (parsed.hostname or "").lower().rstrip(".")
            if scheme != "https":
                errors.append(f"Public ingress URL must use HTTPS (received scheme: {parsed.scheme or 'missing'}).")
            if not host:
                errors.append("Public ingress URL has no valid hostname.")
            elif host == "localhost" or host.endswith(".localhost") or host.endswith(".local"):
                errors.append(f"Public ingress URL cannot target local hostname '{host}'. Provide a public HTTPS tunnel URL.")
            else:
                try:
                    ip_obj = ipaddress.ip_address(host)
                    if (
                        ip_obj.is_private
                        or ip_obj.is_loopback
                        or ip_obj.is_link_local
                        or ip_obj.is_reserved
                        or ip_obj.is_multicast
                        or ip_obj.is_unspecified
                    ):
                        errors.append(f"Public ingress URL cannot target private/loopback/local IP '{host}'.")
                except ValueError:
                    # Valid non-IP public DNS hostname
                    pass
        except Exception:
            errors.append("Malformed public ingress URL.")

    if errors:
        return False, {}, "; ".join(errors)

    config_summary = {
        "meetstream_api_key_configured": bool(meetstream_api_key),
        "meetstream_base_url": getattr(settings, "MEETSTREAM_BASE_URL", "https://api.meetstream.ai"),
        "nvidia_api_key_configured": bool(nvidia_api_key),
        "nvidia_model": getattr(settings, "NVIDIA_TEXT_MODEL", "nvidia/nemotron-3.5-lightning-30b-a3b"),
        "tts_provider": getattr(settings, "TTS_PROVIDER", "mock"),
        "chatterbox_function_id": getattr(settings, "NVIDIA_TTS_FUNCTION_ID", "ddacc747-1269-4fab-bfd9-8f593dead106"),
        "chatterbox_server": getattr(settings, "NVIDIA_TTS_SERVER", "grpc.nvcf.nvidia.com:443"),
        "public_base_url": public_base_url,
    }
    return True, config_summary, "Configuration valid."


def redact_secrets(text: str, extra_secrets: Optional[list] = None) -> str:
    """
    Redacts webhook tokens (hex, tok_-prefixed, alphanumeric with _/-),
    Authorization headers, API keys, and embedded URL credentials from strings.
    Preserves non-sensitive URL scheme, host, route prefix, and interview UUID.
    """
    if not text or not isinstance(text, str):
        return text

    sanitized = text
    if extra_secrets:
        for secret in extra_secrets:
            if secret and isinstance(secret, str):
                sanitized = sanitized.replace(secret, "[REDACTED_TOKEN]")

    # Redact token path segments in MeetStream webhook/control URLs
    sanitized = re.sub(
        r"(/(?:transcript|events|control)/[0-9a-fA-F-]+/)[A-Za-z0-9._~-]+(/?)",
        r"\1[REDACTED_TOKEN]\2",
        sanitized,
    )

    # Redact Authorization headers (Token / Bearer)
    sanitized = re.sub(
        r"(?i)(Authorization\s*:\s*(?:Token|Bearer)\s+)[^\s,;\"']+",
        r"\1[REDACTED]",
        sanitized,
    )
    sanitized = re.sub(
        r"(?i)\b((?:Token|Bearer)\s+)(?:ms_|nvapi-|sk-|tok_)?[A-Za-z0-9._~-]{8,}",
        r"\1[REDACTED]",
        sanitized,
    )

    # Redact common API key prefixes and query/config secrets
    sanitized = re.sub(r"\b(?:nvapi-[A-Za-z0-9_-]+|ms_[A-Za-z0-9_-]+|tok_[A-Za-z0-9_-]+)\b", "[REDACTED_KEY]", sanitized)
    sanitized = re.sub(
        r"(?i)((?:api_key|token|secret|authorization)\s*[=:]\s*)[^\s&,\"']+",
        r"\1[REDACTED]",
        sanitized,
    )
    return sanitized


def sanitize_dispatch_payload(payload: Dict[str, Any], known_token: Optional[str] = None) -> Dict[str, Any]:
    """Deep-copies and redacts sensitive tokens/secrets inside a dispatch payload."""
    extra = [known_token] if known_token else None

    def _sanitize_value(val: Any) -> Any:
        if isinstance(val, dict):
            return {k: _sanitize_value(v) for k, v in val.items()}
        if isinstance(val, list):
            return [_sanitize_value(v) for v in val]
        if isinstance(val, str):
            return redact_secrets(val, extra_secrets=extra)
        return val

    return _sanitize_value(payload)


def construct_dispatch_payload(
    interview: Interview,
    meet_url: str,
    public_base_url: str,
    token: str,
    bot_name: str = "AI Technical Interviewer"
) -> Dict[str, Any]:
    """Builds the MeetStream create_bot payload with live transcription, lifecycle callback, and control WebSocket URLs."""
    clean_base = public_base_url.rstrip("/")
    webhook_url = f"{clean_base}/api/v1/interviews/meetstream/transcript/{interview.id}/{token}/"
    callback_url = f"{clean_base}/api/v1/interviews/meetstream/events/{interview.id}/{token}/"

    # Determine ws/wss scheme based on public_base_url
    ws_scheme = "wss" if clean_base.startswith("https") else "ws"
    parsed_netloc = urlparse(clean_base).netloc
    websocket_url = f"{ws_scheme}://{parsed_netloc}/meetstream/control/{interview.id}/{token}/"

    payload = {
        "meeting_link": meet_url,
        "bot_name": bot_name,
        "audio_required": True,
        "video_required": False,
        "callback_url": callback_url,
        "live_transcription_required": {
            "webhook_url": webhook_url
        },
        "recording_config": {
            "transcript": {
                "provider": {
                    "meetstream_streaming": {
                        "transcription_mode": "sentence"
                    }
                }
            }
        },
        "socket_connection_url": {
            "websocket_url": websocket_url
        },
        "automatic_leave": {
            "waiting_room_timeout": 600,
            "no_one_joined_timeout": 300,
            "everyone_left_timeout": 60
        }
    }
    return payload


def run_dispatch(args) -> int:
    """Main dispatch orchestration."""
    is_live = getattr(args, "live", False)
    mode_str = "EXPLICIT LIVE DISPATCH" if is_live else "DRY-RUN (SAFE SIMULATION)"
    print("=" * 60)
    print(f"MeetStream Test Dispatcher — Mode: {mode_str}")
    print("=" * 60)

    # 1. Isolated runtime override for TTS_PROVIDER if requested
    if getattr(args, "tts_provider", None):
        target_provider = args.tts_provider
        settings.TTS_PROVIDER = target_provider
        os.environ["TTS_PROVIDER"] = target_provider
        print(f"[Config] Injected isolated runtime TTS_PROVIDER: '{target_provider}'")
    else:
        print(f"[Config] Active TTS_PROVIDER: '{settings.TTS_PROVIDER}'")

    public_base = (getattr(args, "public_base_url", None) or os.getenv("PUBLIC_BASE_URL", "") or "").strip()

    # 2. Validation: Google Meet URL
    url_ok, url_msg = validate_google_meet_url(args.meet_url)
    if not url_ok:
        print(f"[ERROR] Google Meet URL validation failed: {url_msg}")
        return 1
    print(f"[PASS] Google Meet URL: {url_msg}")
    print("[NOTE] Google Meet URL validation checks URL syntax only; it does not verify that the meeting exists or that the bot can join.")

    # 3. Validation: Interview
    int_ok, interview, int_msg = validate_interview_for_dispatch(args.interview_id)
    if not int_ok:
        print(f"[ERROR] Interview validation failed: {int_msg}")
        return 1
    print(f"[PASS] Interview status: {int_msg} (ID: {interview.id}, Candidate: {interview.candidate.full_name})")

    # 4. Validation: Configuration
    cfg_ok, cfg_summary, cfg_msg = validate_configuration(public_base)
    if not cfg_ok:
        print(f"[ERROR] Configuration validation failed: {cfg_msg}")
        return 1
    print(f"[PASS] Configuration: {cfg_msg}")

    # 5. Prepare Webhook Token and Construct Payload
    token = interview.meetstream_webhook_token or secrets.token_hex(24)
    payload = construct_dispatch_payload(
        interview=interview,
        meet_url=args.meet_url,
        public_base_url=public_base,
        token=token,
        bot_name=args.bot_name or "AI Technical Interviewer"
    )

    # 6. Display Sanitized Dispatch Summary
    sanitized_payload = sanitize_dispatch_payload(payload, known_token=token)

    print("\n--- Intended Dispatch Payload (Sanitized) ---")
    for k, v in sanitized_payload.items():
        print(f"  {k}: {v}")
    print("--------------------------------------------\n")

    # If DRY RUN (Default) -> STOP HERE
    if not is_live:
        print("[DRY-RUN COMPLETE] All pre-dispatch checks passed.")
        print("[DRY-RUN COMPLETE] ZERO external API requests were made.")
        print("[DRY-RUN COMPLETE] ZERO database modifications occurred.")
        print("To execute a live dispatch, re-run with --live and required confirmations.")
        return 0

    # 7. Live Mode: Safeguards & Interactive Confirmation
    print("\n" + "!" * 60)
    print("WARNING: YOU ARE ABOUT TO EXECUTE A LIVE BOT DISPATCH TO GOOGLE MEET.")
    print(f"Target Interview ID: {interview.id}")
    print(f"Target Google Meet:  {args.meet_url}")
    print(f"TTS Provider:        {settings.TTS_PROVIDER}")
    print("This will create a real MeetStream bot and may consume credits.")
    print("!" * 60 + "\n")

    if not getattr(args, "confirm_yes", False):
        try:
            confirm = input(f"Are you sure you want to create ONE MeetStream bot for interview {interview.id}? [yes/no]: ")
            if confirm.strip().lower() != "yes":
                print("[ABORTED] Dispatch aborted by user.")
                return 0
        except (KeyboardInterrupt, EOFError):
            print("\n[ABORTED] Dispatch interrupted.")
            return 0

    # 8. Atomic Database Revalidation & Lock Claim -> Live Bot Dispatch
    print("[Live] Revalidating interview state under row lock and creating MeetStream bot...")
    try:
        with transaction.atomic():
            interview = (
                Interview.objects.select_for_update()
                .select_related("candidate", "job")
                .get(id=interview.id)
            )
            # Revalidate ALL eligibility & duplicate-dispatch rules under lock immediately before API call
            locked_ok, locked_msg = validate_interview_obj_for_dispatch(interview)
            if not locked_ok:
                raise ValueError(f"Pre-API revalidation failed: {locked_msg}")

            interview.meetstream_webhook_token = token
            interview.meeting_url = args.meet_url
            interview.bot_status = "calling"
            interview.save(update_fields=["meetstream_webhook_token", "meeting_url", "bot_status", "updated_at"])

        # Execute single bot creation request
        client = MeetStreamClient()
        response = client.create_bot_with_live_transcription(
            meeting_link=payload["meeting_link"],
            webhook_url=payload["live_transcription_required"]["webhook_url"],
            socket_url=payload["socket_connection_url"]["websocket_url"],
            callback_url=payload["callback_url"],
            bot_name=payload["bot_name"],
            audio_required=payload["audio_required"],
            video_required=payload["video_required"],
            transcription_mode="sentence",
        )

        bot_id = response.get("bot_id") or response.get("id") or "UNKNOWN_BOT_ID"
        with transaction.atomic():
            interview = Interview.objects.select_for_update().get(id=interview.id)
            interview.meetstream_bot_id = str(bot_id)
            interview.bot_status = "calling"
            interview.save(update_fields=["meetstream_bot_id", "bot_status", "updated_at"])

        print(f"[SUCCESS] MeetStream bot successfully dispatched! (Bot ID: {bot_id})")
        return 0

    except Exception as exc:
        err_msg = redact_secrets(
            str(exc),
            extra_secrets=[
                token,
                getattr(settings, "MEETSTREAM_API_KEY", "") or os.getenv("MEETSTREAM_API_KEY", ""),
                os.getenv("NVIDIA_API_KEY", ""),
            ],
        )
        print(f"[FAILED] MeetStream bot dispatch failed: {err_msg}")
        with transaction.atomic():
            try:
                interview = Interview.objects.select_for_update().get(id=interview.id)
                interview.bot_status = "failed"
                interview.save(update_fields=["bot_status", "updated_at"])
            except Exception:
                pass
        return 1


def main():
    parser = argparse.ArgumentParser(description="Controlled MeetStream AI Interviewer Test Dispatcher")
    parser.add_argument("--interview-id", required=True, help="UUID of the Interview to dispatch")
    parser.add_argument("--meet-url", required=True, help="Google Meet URL (e.g. https://meet.google.com/abc-defg-hij)")
    parser.add_argument("--public-base-url", default=None, help="Public HTTPS base URL for incoming webhooks/WebSockets (e.g. https://xxx.ngrok-free.app)")
    parser.add_argument("--bot-name", default="AI Technical Interviewer", help="Display name for the AI bot in Google Meet")
    parser.add_argument("--tts-provider", choices=["nvidia_chatterbox", "elevenlabs", "mock"], default=None, help="Isolated runtime override for TTS_PROVIDER")
    parser.add_argument("--live", action="store_true", default=False, help="Explicit flag required to perform real API bot dispatch")
    parser.add_argument("--confirm-yes", action="store_true", default=False, help="Non-interactive affirmative confirmation for automated test harnesses")

    args = parser.parse_args()
    exit_code = run_dispatch(args)
    sys.exit(exit_code)


if __name__ == "__main__":
    main()
