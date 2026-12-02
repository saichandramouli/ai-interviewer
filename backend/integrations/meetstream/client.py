import os
import logging
from typing import Optional, Dict, Any
import requests
from django.conf import settings

logger = logging.getLogger(__name__)


class MeetStreamError(Exception):
    """Base exception for MeetStream operations."""
    def __init__(self, message: str, status_code: Optional[int] = None, details: Optional[Dict[str, Any]] = None):
        super().__init__(message)
        self.status_code = status_code
        self.details = details or {}


class MeetStreamAuthError(MeetStreamError):
    """Raised when authentication fails."""
    pass


class MeetStreamClient:
    """
    Client for interacting with the MeetStream Meeting Bot API.
    Handles bot dispatch with native live transcription.
    """

    DEFAULT_BASE_URL = "https://api.meetstream.ai"

    def __init__(self, api_key: Optional[str] = None, base_url: Optional[str] = None):
        raw_key = api_key or os.getenv("MEETSTREAM_API_KEY", getattr(settings, "MEETSTREAM_API_KEY", ""))
        self.api_key = raw_key.strip("\"' \t\r\n") if raw_key else ""
        self.base_url = (base_url or os.getenv("MEETSTREAM_BASE_URL", getattr(settings, "MEETSTREAM_BASE_URL", self.DEFAULT_BASE_URL))).rstrip("/")
        self.session = requests.Session()

    def _get_headers(self) -> Dict[str, str]:
        if not self.api_key:
            raise MeetStreamAuthError("MeetStream API key is not configured.", status_code=401)
        return {
            "Authorization": f"Token {self.api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

    def create_bot_with_live_transcription(
        self,
        meeting_link: str,
        webhook_url: str,
        socket_url: Optional[str] = None,
        bot_name: str = "AI Technical Interviewer",
        audio_required: bool = True,
        video_required: bool = False,
        transcription_mode: str = "sentence",
        callback_url: Optional[str] = None,
        extra_config: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """
        Creates a bot configured with MeetStream native live transcription (meetstream_streaming)
        and optional external meeting control WebSocket (socket_connection_url).
        """
        endpoint = f"{self.base_url}/api/v1/bots/create_bot"

        payload = {
            "meeting_link": meeting_link,
            "bot_name": bot_name,
            "audio_required": audio_required,
            "video_required": video_required,
            "live_transcription_required": {
                "webhook_url": webhook_url
            },
            "recording_config": {
                "transcript": {
                    "provider": {
                        "meetstream_streaming": {
                            "transcription_mode": transcription_mode
                        }
                    }
                }
            },
            "automatic_leave": {
                "waiting_room_timeout": 600,
                "no_one_joined_timeout": 300,
                "everyone_left_timeout": 60
            }
        }

        if socket_url:
            payload["socket_connection_url"] = {
                "websocket_url": socket_url
            }

        if callback_url:
            payload["callback_url"] = callback_url

        if extra_config:
            payload.update(extra_config)

        try:
            response = self.session.post(
                endpoint,
                headers=self._get_headers(),
                json=payload,
                timeout=30.0,
            )
            if response.status_code in (200, 201):
                return response.json()

            error_details = {}
            try:
                error_details = response.json()
            except Exception:
                error_details = {"text": response.text}

            logger.error("MeetStream create_bot failed (HTTP %s): %s", response.status_code, error_details)
            raise MeetStreamError(
                f"MeetStream bot creation failed with HTTP {response.status_code}.",
                status_code=response.status_code,
                details=error_details,
            )
        except requests.RequestException as exc:
            logger.error("Network or timeout error contacting MeetStream: %s", str(exc))
            raise MeetStreamError(f"Network error contacting MeetStream: {str(exc)}")

    def get_bot_status(self, bot_id: str) -> Dict[str, Any]:
        """
        Retrieves the current status of a bot via GET /api/v1/bots/{bot_id}/status.
        """
        endpoint = f"{self.base_url}/api/v1/bots/{bot_id}/status"
        try:
            response = self.session.get(
                endpoint,
                headers=self._get_headers(),
                timeout=15.0,
            )
            if response.status_code == 200:
                return response.json()

            error_details = {}
            try:
                error_details = response.json()
            except Exception:
                error_details = {"text": response.text}

            logger.error("MeetStream get_bot_status failed (HTTP %s): %s", response.status_code, error_details)
            raise MeetStreamError(
                f"MeetStream get_bot_status failed with HTTP {response.status_code}.",
                status_code=response.status_code,
                details=error_details,
            )
        except requests.RequestException as exc:
            logger.error("Network error fetching bot status for %s: %s", bot_id, str(exc))
            raise MeetStreamError(f"Network error fetching bot status: {str(exc)}")
