import os
import json
import time
import uuid
import logging
import asyncio
from collections import OrderedDict
from typing import Dict, Any, Optional, List
from channels.generic.websocket import AsyncWebsocketConsumer
from django.conf import settings
from django.utils import timezone
from asgiref.sync import sync_to_async

from interviews.services.ws_presence import (
    get_heartbeat_interval_seconds,
    get_max_idle_refresh_seconds,
    refresh_ws_presence,
    register_ws_presence,
    remove_channel_from_redis_group,
    remove_ws_presence_if_owner,
)

logger = logging.getLogger(__name__)

PCM_BYTES_PER_SECOND = 96000  # 48,000 Hz * 1 channel * 2 bytes/sample (PCM16 LE)
AUDIO_PACING_FACTOR = 0.80    # MeetStream reference default; configurable via MEETSTREAM_AUDIO_PACING_FACTOR


def get_audio_pacing_factor() -> float:
    raw = getattr(settings, "MEETSTREAM_AUDIO_PACING_FACTOR", AUDIO_PACING_FACTOR)
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return AUDIO_PACING_FACTOR
    return val if 0.50 <= val <= 1.25 else AUDIO_PACING_FACTOR


def pcm16_duration_seconds(raw_pcm_bytes: int) -> float:
    """Calculates audio duration in seconds for 48 kHz mono 16-bit PCM."""
    if raw_pcm_bytes <= 0:
        return 0.0
    return raw_pcm_bytes / float(PCM_BYTES_PER_SECOND)


def base64_pcm16_duration_seconds(base64_pcm16: str) -> float:
    """Computes PCM16 duration from a base64 string without allocating decoded buffers."""
    if not base64_pcm16:
        return 0.0
    stripped = base64_pcm16.strip()
    if not stripped:
        return 0.0
    padding = 2 if stripped.endswith("==") else (1 if stripped.endswith("=") else 0)
    raw_bytes = max(0, (len(stripped) * 3) // 4 - padding)
    return pcm16_duration_seconds(raw_bytes)


class MeetStreamBridgeManager:
    """
    In-memory registry of active MeetStream control WebSocket connections.
    Maps interview_id -> active consumer instance with strict interview isolation.
    """
    _active_bridges: Dict[str, "MeetStreamControlConsumer"] = {}
    _bot_to_interview: Dict[str, str] = {}

    @classmethod
    def register(cls, interview_id: str, bot_id: Optional[str], consumer: "MeetStreamControlConsumer"):
        # If an existing bridge exists for this interview, safely disconnect/replace
        old_consumer = cls._active_bridges.get(interview_id)
        if old_consumer and old_consumer != consumer:
            logger.info("Replacing previous active bridge consumer for interview %s", interview_id)

        cls._active_bridges[interview_id] = consumer
        if bot_id:
            cls._bot_to_interview[bot_id] = interview_id
        logger.info("Registered MeetStream control bridge for interview %s (bot=%s)", interview_id, bot_id or "unknown")

    @classmethod
    def unregister(cls, interview_id: str, bot_id: Optional[str] = None, consumer: Optional["MeetStreamControlConsumer"] = None):
        # Strict interview isolation: only unregister if this consumer is the currently registered one
        current_bridge = cls._active_bridges.get(interview_id)
        if consumer is None or current_bridge == consumer:
            if interview_id in cls._active_bridges:
                del cls._active_bridges[interview_id]
            if bot_id and bot_id in cls._bot_to_interview:
                del cls._bot_to_interview[bot_id]
            logger.info("Unregistered MeetStream control bridge for interview %s", interview_id)
        else:
            logger.info("Skipping unregister for interview %s: consumer instance is not the active bridge", interview_id)

    @classmethod
    def get_bridge(cls, interview_id: str) -> Optional["MeetStreamControlConsumer"]:
        return cls._active_bridges.get(interview_id)

    @classmethod
    def get_interview_id_for_bot(cls, bot_id: str) -> Optional[str]:
        return cls._bot_to_interview.get(bot_id)

    @classmethod
    def clear_all(cls):
        """Helper for test suites to ensure clean state."""
        cls._active_bridges.clear()
        cls._bot_to_interview.clear()


class MeetStreamControlConsumer(AsyncWebsocketConsumer):
    """
    Handles MeetStream external meeting control WebSocket connections.
    URL: /meetstream/control/<uuid:interview_id>/<str:token>/
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.interview_id: Optional[str] = None
        self.token: Optional[str] = None
        self.bot_id: Optional[str] = None
        self.group_name: Optional[str] = None
        self.playback_state: str = "IDLE"  # IDLE, GENERATING, PLAYING, INTERRUPTED, COMPLETED, FAILED
        self._interrupted: bool = False
        self._interrupt_event: Optional[asyncio.Event] = None
        self._playback_task: Optional[asyncio.Task] = None
        self._heartbeat_task: Optional[asyncio.Task] = None
        self._connection_id: Optional[str] = None
        self._connected_at_epoch: Optional[float] = None
        self._last_activity_epoch: Optional[float] = None
        self._last_activity_monotonic: Optional[float] = None
        self._disconnected: bool = False
        self._cleanup_completed: bool = False
        self._active_playback_id: Optional[str] = None
        self._active_turn_number: Optional[int] = None
        self._last_playback_id: Optional[str] = None
        self._last_turn_number: Optional[int] = None
        self._recent_playbacks: "OrderedDict[str, Dict[str, Any]]" = OrderedDict()
        self._max_recent_playbacks: int = 20
        self._interrupted_playback_ids: set = set()
        self.last_ack_status: Optional[str] = None
        self.last_interrupt_ack_status: Optional[str] = None
        self.acked_sent_count: int = 0
        self.acked_failed_count: int = 0

    def _register_playback_tracker(self, playback_id: Optional[str], turn_number: Optional[int]) -> None:
        """Registers or resets a bounded per-connection playback metadata entry (never stores audio/PII)."""
        if not playback_id:
            return
        entry = {
            "playback_id": playback_id,
            "turn_number": turn_number,
            "started_at": time.time(),
            "chunks_sent": 0,
            "acked_sent": False,
            "ack_count": 0,
        }
        if playback_id in self._recent_playbacks:
            self._recent_playbacks.move_to_end(playback_id)
        self._recent_playbacks[playback_id] = entry

        while len(self._recent_playbacks) > self._max_recent_playbacks:
            evicted = False
            for candidate_id in list(self._recent_playbacks.keys()):
                if candidate_id != self._active_playback_id:
                    self._recent_playbacks.pop(candidate_id, None)
                    evicted = True
                    break
            if not evicted:
                break

    def _get_interrupt_event(self) -> asyncio.Event:
        if self._interrupt_event is None:
            self._interrupt_event = asyncio.Event()
        return self._interrupt_event

    def _monotonic_time(self) -> float:
        return asyncio.get_running_loop().time()

    @staticmethod
    def _get_group_join_timeout() -> float:
        """Returns a bounded timeout (seconds) for Redis/Channels group registration."""
        raw = getattr(settings, "MEETSTREAM_WS_GROUP_JOIN_TIMEOUT", 3.0)
        try:
            timeout = float(raw)
        except (TypeError, ValueError):
            return 3.0
        return timeout if timeout > 0 else 3.0

    async def connect(self):
        self.interview_id = str(self.scope['url_route']['kwargs']['interview_id'])
        self.token = str(self.scope['url_route']['kwargs']['token'])
        self.group_name = f"meetstream_bridge_{self.interview_id}"
        self._connection_id = uuid.uuid4().hex
        self._disconnected = False
        self._cleanup_completed = False

        logger.info("MeetStream control WebSocket connection attempt for interview %s", self.interview_id)

        # 1. Authenticate token, non-terminal status, and interview record
        interview = await sync_to_async(self._get_interview)(self.interview_id, self.token)
        if not interview:
            logger.warning("Rejecting control WebSocket: Authentication failed for interview %s", self.interview_id)
            await self.close(code=4401)
            return

        if self._is_interview_record_terminal(interview):
            logger.warning("Rejecting control WebSocket: Interview %s is already terminal (%s / %s)", self.interview_id, interview.status, interview.bot_status)
            await self.close(code=4409)
            return

        stored_bot_id = (getattr(interview, "meetstream_bot_id", None) or "").strip()
        self.bot_id = stored_bot_id or None

        # 2. Require a working channel layer and join group with a bounded timeout before accepting
        if not self.channel_layer or not self.group_name:
            logger.error("Rejecting control WebSocket: Channel layer unavailable for interview %s", self.interview_id)
            await self.close(code=4503)
            return

        join_timeout = self._get_group_join_timeout()
        try:
            await asyncio.wait_for(
                self.channel_layer.group_add(self.group_name, self.channel_name),
                timeout=join_timeout,
            )
            logger.info("Joined Channels group %s for interview %s", self.group_name, self.interview_id)
        except (asyncio.TimeoutError, Exception) as grp_err:
            logger.error(
                "Rejecting control WebSocket for interview %s: Channels group_add failed/timed out after %.2fs: %s",
                self.interview_id,
                join_timeout,
                grp_err,
            )
            await self._cleanup_connection_resources(close_code=4503)
            await self.close(code=4503)
            return

        # 3. Register Redis liveness presence (strictly required when RedisChannelLayer is active)
        now_epoch = time.time()
        self._connected_at_epoch = now_epoch
        self._last_activity_epoch = now_epoch
        self._last_activity_monotonic = self._monotonic_time()
        presence_registered = await sync_to_async(register_ws_presence)(
            self.interview_id,
            self._connection_id,
            self.channel_name,
            bot_id=self.bot_id,
            connected_at=now_epoch,
            last_activity_at=now_epoch,
        )
        if not presence_registered and hasattr(self.channel_layer, "_group_key"):
            logger.error(
                "Rejecting control WebSocket for interview %s: Redis presence registration failed",
                self.interview_id,
            )
            await self._cleanup_connection_resources(close_code=4503)
            await self.close(code=4503)
            return

        # 4. Register in-memory bridge and accept only after Channels + presence registration succeed
        try:
            MeetStreamBridgeManager.register(self.interview_id, self.bot_id, self)
            await self.accept()
            self._record_verified_ws_activity(refresh_redis=False)
            self._heartbeat_task = asyncio.create_task(self._presence_heartbeat_loop())
        except Exception as accept_err:
            logger.error("Error accepting control WebSocket for interview %s: %s", self.interview_id, accept_err)
            await self._cleanup_connection_resources(close_code=4503)
            raise

        logger.info(
            "MeetStream control WebSocket authenticated & accepted for interview %s (bot=%s)",
            self.interview_id, self.bot_id or "pending_handshake"
        )

    @staticmethod
    def _is_interview_record_terminal(interview) -> bool:
        from interviews.models import Interview
        if not interview:
            return True
        if interview.status in (
            Interview.STATUS_COMPLETED,
            Interview.STATUS_FAILED,
            Interview.STATUS_CANCELLED,
        ):
            return True
        bot_status = (getattr(interview, "bot_status", None) or "").strip().lower()
        return bot_status in ("done", "failed")

    def _record_verified_ws_activity(self, refresh_redis: bool = False) -> None:
        self._last_activity_epoch = time.time()
        try:
            self._last_activity_monotonic = self._monotonic_time()
        except RuntimeError:
            pass
        if (
            refresh_redis
            and not self._disconnected
            and self.interview_id
            and self._connection_id
            and self.channel_name
        ):
            refresh_ws_presence(
                self.interview_id,
                self._connection_id,
                self.channel_name,
                bot_id=self.bot_id,
                connected_at=self._connected_at_epoch,
                last_activity_at=self._last_activity_epoch,
            )

    def is_connection_dead(self) -> bool:
        if self._disconnected:
            return True
        max_idle = get_max_idle_refresh_seconds()
        if max_idle > 0 and self._last_activity_monotonic is not None:
            idle_seconds = self._monotonic_time() - self._last_activity_monotonic
            if idle_seconds > max_idle:
                return True
        return False

    async def _presence_heartbeat_loop(self):
        """
        Refreshes the short-TTL Redis presence key while this consumer is live, bounded by:
        - consumer disconnect / exception state
        - Redis ownership matching this connection_id (prevents resurrecting terminal/replaced keys)
        - maximum unverified idle horizon (prevents refreshing silent half-open sockets forever)
        """
        try:
            while not self._disconnected:
                interval = get_heartbeat_interval_seconds()
                await asyncio.sleep(interval)

                if self._disconnected:
                    break

                max_idle = get_max_idle_refresh_seconds()
                if max_idle > 0 and self._last_activity_monotonic is not None:
                    idle_elapsed = self._monotonic_time() - self._last_activity_monotonic
                    if idle_elapsed > max_idle:
                        logger.warning(
                            "WebSocket idle horizon exceeded (%.1fs > %.1fs) for interview %s; halting presence refresh and closing transport.",
                            idle_elapsed, max_idle, self.interview_id,
                        )
                        await self._cleanup_connection_resources(close_code=4408)
                        try:
                            await self.close(code=4408)
                        except Exception:
                            pass
                        break

                still_owner = await sync_to_async(refresh_ws_presence)(
                    self.interview_id,
                    self._connection_id,
                    self.channel_name,
                    bot_id=self.bot_id,
                    connected_at=self._connected_at_epoch,
                    last_activity_at=self._last_activity_epoch,
                )
                if not still_owner:
                    logger.info(
                        "Stopping WebSocket presence heartbeat for interview %s: key expired or ownership changed.",
                        self.interview_id,
                    )
                    break
        except asyncio.CancelledError:
            raise
        except Exception as hb_err:
            logger.warning("WebSocket presence heartbeat loop error for interview %s: %s", self.interview_id, hb_err)

    async def _cleanup_connection_resources(self, close_code: int = 1000):
        """Idempotent cleanup of heartbeat, bridge registry, Redis presence, and channel group."""
        self._disconnected = True
        self._interrupted = True
        self._get_interrupt_event().set()

        if self._cleanup_completed:
            return
        self._cleanup_completed = True

        current_task = asyncio.current_task()
        if self._heartbeat_task and not self._heartbeat_task.done() and self._heartbeat_task is not current_task:
            self._heartbeat_task.cancel()
            try:
                await self._heartbeat_task
            except asyncio.CancelledError:
                pass
            except Exception as hb_err:
                logger.debug("Heartbeat task cleanup note for interview %s: %s", self.interview_id, hb_err)

        if self.interview_id:
            MeetStreamBridgeManager.unregister(self.interview_id, self.bot_id, consumer=self)

        if self.interview_id and self._connection_id:
            await sync_to_async(remove_ws_presence_if_owner)(self.interview_id, self._connection_id)

        if self.group_name and self.channel_layer:
            discarded = False
            try:
                await asyncio.wait_for(
                    self.channel_layer.group_discard(self.group_name, self.channel_name),
                    timeout=self._get_group_join_timeout(),
                )
                discarded = True
            except Exception as e:
                logger.warning("Error discarding channel group %s: %s", self.group_name, e)
            if not discarded and self.interview_id and self.channel_name:
                await sync_to_async(remove_channel_from_redis_group)(
                    self.interview_id, self.channel_name, self.channel_layer
                )

    def _get_interview(self, interview_id: str, token: str):
        from interviews.models import Interview
        from interviews.services.meetstream_service import TranscriptProcessingService
        try:
            int_obj = Interview.objects.get(id=interview_id)
            if TranscriptProcessingService.verify_webhook_token(int_obj, token):
                return int_obj
            return None
        except (Interview.DoesNotExist, ValueError):
            return None

    def _record_disconnect_event(
        self,
        interview_id: str,
        close_code: Any,
        connection_id: Optional[str],
        bot_id: Optional[str],
        connected_at_epoch: Optional[float],
        last_activity_epoch: Optional[float],
    ) -> None:
        from datetime import datetime, timezone as dt_timezone
        from interviews.models import Interview, InterviewEvent

        now_epoch = time.time()
        duration_s = (
            round(max(0.0, now_epoch - connected_at_epoch), 3)
            if connected_at_epoch is not None
            else None
        )
        last_activity_age_s = (
            round(max(0.0, now_epoch - last_activity_epoch), 3)
            if last_activity_epoch is not None
            else None
        )
        last_activity_iso = (
            datetime.fromtimestamp(last_activity_epoch, tz=dt_timezone.utc).isoformat()
            if last_activity_epoch is not None
            else None
        )
        is_normal_close = close_code in (1000, 1001)
        event_status = (
            InterviewEvent.STATUS_PROCESSED
            if is_normal_close
            else InterviewEvent.STATUS_FAILED
        )
        idem_key = f"meetstream_ws_disconnected_{interview_id}_{connection_id or uuid.uuid4().hex}"
        try:
            interview = Interview.objects.filter(id=interview_id).first()
            if not interview:
                return
            InterviewEvent.objects.get_or_create(
                idempotency_key=idem_key,
                defaults={
                    "interview": interview,
                    "event_type": "meetstream_ws_disconnected",
                    "processing_status": event_status,
                    "error_message": "" if is_normal_close else f"websocket_closed_{close_code}",
                    "payload": {
                        "close_code": close_code,
                        "is_normal_close": is_normal_close,
                        "bot_id": bot_id or "",
                        "connection_id": connection_id or "",
                        "connection_duration_seconds": duration_s,
                        "last_activity_at": last_activity_iso,
                        "last_activity_age_seconds": last_activity_age_s,
                        "disconnected_at": timezone.now().isoformat(),
                    },
                },
            )
        except Exception as err:
            logger.warning("Non-fatal error persisting WS disconnect event for %s: %s", interview_id, err)

    async def disconnect(self, close_code):
        # Unregister bridge, clear Redis presence, cancel heartbeat & halt playback immediately
        self._disconnected = True
        self._interrupted = True
        self._get_interrupt_event().set()

        if self.interview_id:
            MeetStreamBridgeManager.unregister(self.interview_id, self.bot_id, consumer=self)

        active_pid = self._active_playback_id
        active_turn = self._active_turn_number
        if self._playback_task and not self._playback_task.done():
            self._playback_task.cancel()
            try:
                await self._playback_task
            except asyncio.CancelledError:
                pass
            except Exception as task_err:
                logger.warning("Playback task error during disconnect for interview %s: %s", self.interview_id, task_err)

        if self.interview_id and active_pid:
            await sync_to_async(self._finalize_playback_lifecycle)(
                self.interview_id,
                active_pid,
                active_turn,
                0,
                0,
                interrupted=False,
                failed=True,
                reason=f"websocket_disconnected_{close_code}",
            )

        if self.interview_id and self._connected_at_epoch is not None:
            await sync_to_async(self._record_disconnect_event)(
                self.interview_id,
                close_code,
                self._connection_id,
                self.bot_id,
                self._connected_at_epoch,
                self._last_activity_epoch,
            )

        await self._cleanup_connection_resources(close_code=close_code)
        self._recent_playbacks.clear()
        self._last_playback_id = None
        self._last_turn_number = None

        if self.interview_id:
            logger.info("MeetStream control WebSocket disconnected for interview %s (code=%s)", self.interview_id, close_code)

    async def receive(self, text_data=None, bytes_data=None):
        if not text_data:
            return

        try:
            payload = json.loads(text_data)
        except Exception:
            logger.warning("Non-JSON message received on control WebSocket for interview %s", self.interview_id)
            return

        if not isinstance(payload, dict):
            logger.warning("Unexpected non-object JSON payload on control WebSocket for interview %s", self.interview_id)
            return

        msg_type = payload.get("type") or payload.get("command")
        logger.debug("Received control WebSocket message for interview %s: %s", self.interview_id, msg_type)
        await sync_to_async(self._record_verified_ws_activity)(True)

        if msg_type in ("ready", "connected"):
            # Bot handshake: {"type": "ready", "bot_id": "...", "message": "..."}
            # If bot_id is explicitly provided, validate it is a non-empty string.
            # If omitted (absent or None), allow only when this authenticated WS is already
            # bound and the interview has a stored meetstream_bot_id.
            if "bot_id" in payload and payload.get("bot_id") is not None:
                raw_bot_id = payload.get("bot_id")
                if not isinstance(raw_bot_id, str) or not raw_bot_id.strip():
                    logger.warning(
                        "Ignoring %s handshake with malformed/blank bot_id on interview %s",
                        msg_type,
                        self.interview_id,
                    )
                    return
                incoming_bot_id = raw_bot_id.strip()
            else:
                incoming_bot_id = ""

            is_valid, resolved_bot_id = await sync_to_async(self._validate_and_activate_bot_handshake)(
                self.interview_id,
                incoming_bot_id,
                self.bot_id,
            )
            if not is_valid:
                logger.warning(
                    "Ignoring %s handshake for interview %s: bot identity %r rejected (expected=%r)",
                    msg_type,
                    self.interview_id,
                    incoming_bot_id or "<omitted>",
                    resolved_bot_id or self.bot_id,
                )
                return

            self.bot_id = resolved_bot_id
            MeetStreamBridgeManager.register(self.interview_id, self.bot_id, self)
            await sync_to_async(self._record_verified_ws_activity)(True)
            logger.info("Bot handshake '%s' validated for bot %s on interview %s", msg_type, self.bot_id, self.interview_id)

            # Send handshake acknowledgement back to MeetStream bot
            ack_msg = {
                "type": "ready_ack",
                "status": "ready",
                "interview_id": self.interview_id,
                "bot_id": self.bot_id or "",
                "timestamp": timezone.now().isoformat()
            }
            await self.send(text_data=json.dumps(ack_msg))
            self._record_verified_ws_activity(refresh_redis=False)
            logger.info("Sent handshake acknowledgement (ready_ack) to bot %s for interview %s", self.bot_id, self.interview_id)

            # Record transport readiness separately from meeting admission.
            # Enqueue initial greeting ONLY if authenticated meeting admission (e.g. InMeeting)
            # has ALREADY been confirmed.
            should_trigger = await sync_to_async(self._record_transport_ready_and_check_greeting)(
                self.interview_id,
                msg_type,
                self.bot_id,
            )
            if should_trigger:
                await sync_to_async(self._trigger_greeting_task)(self.interview_id)
            else:
                await self._schedule_pending_audio_replay()

        elif msg_type in ("sendaudio", "interrupt"):
            incoming_bot_id = payload.get("bot_id")
            if incoming_bot_id and self.bot_id and str(incoming_bot_id) != str(self.bot_id):
                logger.warning(
                    "Ignoring %s status frame with mismatched bot_id=%s (expected=%s) on interview %s",
                    msg_type, incoming_bot_id, self.bot_id, self.interview_id
                )
                return

            ack_status = payload.get("status")
            raw_incoming_pb = payload.get("playback_id")
            incoming_playback_id = (
                raw_incoming_pb.strip()
                if isinstance(raw_incoming_pb, str) and raw_incoming_pb.strip()
                else None
            )
            matched_entry = (
                self._recent_playbacks.get(incoming_playback_id)
                if incoming_playback_id
                else None
            )
            is_correlated = matched_entry is not None

            if msg_type == "sendaudio":
                self.last_ack_status = ack_status
                if ack_status == "sent":
                    # Note: 'sent' indicates command acceptance by MeetStream bot, NOT confirmed Google Meet playback.
                    self.acked_sent_count += 1
                    is_duplicate = bool(matched_entry and matched_entry.get("acked_sent"))
                    if is_correlated:
                        matched_entry["ack_count"] = int(matched_entry.get("ack_count") or 0) + 1
                        matched_entry["acked_sent"] = True
                        turn_num = matched_entry.get("turn_number")
                        chunks_tx = int(matched_entry.get("chunks_sent") or 0)
                    else:
                        turn_num = self._active_turn_number if self._active_turn_number is not None else self._last_turn_number
                        ref_id = self._active_playback_id or self._last_playback_id
                        ref_entry = self._recent_playbacks.get(ref_id) if ref_id else None
                        chunks_tx = int(ref_entry.get("chunks_sent") or 0) if ref_entry else 0

                    ack_ts = timezone.now().isoformat()
                    logger.info(
                        "MeetStream sendaudio status=sent ack: interview=%s bot=%s conn=%s ts=%s "
                        "active_playback_id=%s last_playback_id=%s incoming_playback_id=%s turn=%s "
                        "chunks_sent=%d correlated=%s duplicate=%s diag_sent_count=%d",
                        self.interview_id,
                        self.bot_id or incoming_bot_id or "unknown",
                        self._connection_id or "",
                        ack_ts,
                        self._active_playback_id or "",
                        self._last_playback_id or "",
                        incoming_playback_id or "",
                        turn_num,
                        chunks_tx,
                        is_correlated,
                        is_duplicate,
                        self.acked_sent_count,
                    )

                    if self.interview_id and is_correlated:
                        if not is_duplicate:
                            await sync_to_async(self._record_vendor_ack_telemetry)(
                                self.interview_id,
                                incoming_playback_id,
                                msg_type,
                                ack_status,
                                matched_entry["ack_count"],
                                self.acked_failed_count,
                            )
                            await sync_to_async(self._record_audio_ack_and_mark_delivered)(
                                self.interview_id,
                                incoming_playback_id,
                                matched_entry.get("turn_number"),
                                self._connection_id or "",
                            )
                    elif self.interview_id:
                        await sync_to_async(self._record_uncorrelated_ack_telemetry)(
                            interview_id=self.interview_id,
                            bot_id=self.bot_id or incoming_bot_id or "",
                            connection_id=self._connection_id or "",
                            ack_status=ack_status,
                            active_playback_id=self._active_playback_id or "",
                            last_playback_id=self._last_playback_id or "",
                            incoming_playback_id=incoming_playback_id or "",
                            turn_number=turn_num,
                            chunks_sent=chunks_tx,
                            ack_ts=ack_ts,
                        )
                elif ack_status == "failed":
                    self.acked_failed_count += 1
                    logger.warning(
                        "MeetStream sendaudio command reported status=failed by bot %s for interview %s (correlated=%s)",
                        self.bot_id or incoming_bot_id or "unknown", self.interview_id, is_correlated,
                    )
                    if self.interview_id and is_correlated:
                        await sync_to_async(self._record_vendor_ack_telemetry)(
                            self.interview_id,
                            incoming_playback_id,
                            msg_type,
                            ack_status,
                            int(matched_entry.get("ack_count") or 0),
                            self.acked_failed_count,
                        )
                    elif self.interview_id:
                        await sync_to_async(self._record_uncorrelated_ack_telemetry)(
                            interview_id=self.interview_id,
                            bot_id=self.bot_id or incoming_bot_id or "",
                            connection_id=self._connection_id or "",
                            ack_status=ack_status,
                            active_playback_id=self._active_playback_id or "",
                            last_playback_id=self._last_playback_id or "",
                            incoming_playback_id=incoming_playback_id or "",
                            turn_number=self._active_turn_number if self._active_turn_number is not None else self._last_turn_number,
                            chunks_sent=0,
                            ack_ts=timezone.now().isoformat(),
                        )
                elif ack_status == "cleared":
                    logger.info(
                        "MeetStream sendaudio command status=cleared by bot %s for interview %s",
                        self.bot_id or incoming_bot_id or "unknown", self.interview_id
                    )
                    if self.interview_id and is_correlated:
                        await sync_to_async(self._record_vendor_ack_telemetry)(
                            self.interview_id,
                            incoming_playback_id,
                            msg_type,
                            ack_status,
                            int(matched_entry.get("ack_count") or 0),
                            self.acked_failed_count,
                        )
                else:
                    logger.info(
                        "MeetStream sendaudio status=%r received for bot %s on interview %s",
                        ack_status, self.bot_id or incoming_bot_id or "unknown", self.interview_id
                    )
            else:
                self.last_interrupt_ack_status = ack_status
                if ack_status in ("cleared", "sent", "failed"):
                    logger.info(
                        "Bot interrupt acknowledgement status=%s for bot %s on interview %s",
                        ack_status, self.bot_id or incoming_bot_id or "unknown", self.interview_id
                    )
                    target_int_pb = incoming_playback_id if is_correlated else self._active_playback_id
                    if self.interview_id and target_int_pb:
                        await sync_to_async(self._record_vendor_ack_telemetry)(
                            self.interview_id,
                            target_int_pb,
                            msg_type,
                            ack_status,
                            self.acked_sent_count,
                            self.acked_failed_count,
                        )
                else:
                    logger.info(
                        "Bot interrupt status=%r received for bot %s on interview %s",
                        ack_status, self.bot_id or incoming_bot_id or "unknown", self.interview_id
                    )

        elif msg_type == "ping":
            await self.send(text_data=json.dumps({"type": "pong", "timestamp": timezone.now().isoformat()}))

        else:
            logger.debug("Unhandled control WebSocket message type %r for interview %s", msg_type, self.interview_id)

    def _validate_and_activate_bot_handshake(
        self,
        interview_id: Optional[str],
        incoming_bot_id: str,
        expected_bot_id: Optional[str] = None,
    ) -> tuple:
        """
        Atomically validates an incoming ready/connected bot_id against the interview's
        stored meetstream_bot_id (and bound consumer identity) before setting bot_status='in_call'.
        Omitted bot_id is allowed only when the authenticated WebSocket is already bound
        and matches the interview's stored meetstream_bot_id.
        """
        if not interview_id:
            return False, (expected_bot_id or "")

        from django.db import transaction
        from interviews.models import Interview

        with transaction.atomic():
            locked_interview = Interview.objects.select_for_update().filter(id=interview_id).first()
            if not locked_interview:
                return False, (expected_bot_id or "")

            stored_bot_id = (locked_interview.meetstream_bot_id or "").strip()
            bound_bot_id = (expected_bot_id or "").strip()

            if incoming_bot_id:
                auth_bot_id = stored_bot_id or bound_bot_id
                if auth_bot_id and incoming_bot_id != auth_bot_id:
                    return False, auth_bot_id
                resolved_bot_id = auth_bot_id or incoming_bot_id
            else:
                if not stored_bot_id or not bound_bot_id or stored_bot_id != bound_bot_id:
                    return False, (stored_bot_id or bound_bot_id)
                resolved_bot_id = stored_bot_id

            if self._is_interview_record_terminal(locked_interview):
                return False, resolved_bot_id

            # WebSocket ready/connected indicates transport readiness ONLY, never meeting admission.
            # Preserve 'in_call' only if already admitted; otherwise avoid promoting idle/calling to in_call.
            update_fields = []
            if not locked_interview.bot_status or locked_interview.bot_status == "idle":
                locked_interview.bot_status = "calling"
                update_fields.append("bot_status")
            if not locked_interview.meetstream_bot_id:
                locked_interview.meetstream_bot_id = resolved_bot_id
                update_fields.append("meetstream_bot_id")
            if update_fields:
                update_fields.append("updated_at")
                locked_interview.save(update_fields=update_fields)
            return True, resolved_bot_id

    def _record_transport_ready_and_check_greeting(
        self,
        interview_id: str,
        handshake_type: str,
        bot_id: Optional[str],
    ) -> bool:
        from interviews.services.meetstream_service import TranscriptProcessingService
        return TranscriptProcessingService.record_ws_transport_ready_and_should_greet(
            interview_id=interview_id,
            handshake_type=handshake_type,
            bot_id=bot_id or "",
            channel_name=self.channel_name or "",
        )

    def _is_interview_terminal_in_db(self, interview_id: Optional[str]) -> bool:
        if not interview_id:
            return True
        from interviews.services.meetstream_service import TranscriptProcessingService
        return TranscriptProcessingService.is_interview_terminal_by_id(interview_id)

    def _preflight_stream_checks(self, interview_id: Optional[str], playback_id: Optional[str]) -> tuple:
        """Single-roundtrip preflight check for terminal status and pre-interruption state."""
        is_terminal = self._is_interview_terminal_in_db(interview_id)
        if is_terminal:
            return True, False
        return False, self._is_playback_interrupted_in_db(interview_id, playback_id)

    def _update_bot_status(self, interview_id: str, bot_id: str, status_str: str):
        from interviews.models import Interview
        Interview.objects.filter(id=interview_id).exclude(
            status__in=(Interview.STATUS_COMPLETED, Interview.STATUS_CANCELLED, Interview.STATUS_FAILED)
        ).update(
            meetstream_bot_id=bot_id,
            bot_status=status_str,
        )

    def _trigger_greeting_task(self, interview_id: str):
        from interviews.tasks import trigger_initial_ai_greeting
        try:
            trigger_initial_ai_greeting.delay(interview_id)
            logger.info("Enqueued trigger_initial_ai_greeting task for interview %s", interview_id)
        except Exception as err:
            logger.error("Failed to enqueue initial AI greeting task for interview %s: %s", interview_id, err)

    async def _schedule_pending_audio_replay(self):
        if getattr(self, "_replay_task", None) and not self._replay_task.done():
            return
        self._replay_task = asyncio.create_task(self._run_pending_audio_replay())

    async def _run_pending_audio_replay(self):
        if not self.interview_id or not self._connection_id or self._disconnected:
            return
        prepared = None
        try:
            prepared = await sync_to_async(self._prepare_pending_audio_replay)(
                self.interview_id,
                self.bot_id or "",
                self._connection_id,
            )
            if not isinstance(prepared, dict) or prepared.get("status") != "prepared":
                return

            if self._disconnected:
                await sync_to_async(self._finalize_pending_audio_replay)(
                    self.interview_id,
                    self._connection_id,
                    prepared,
                    {"delivered": 0, "total": len(prepared.get("chunks") or []), "interrupted": False, "failed": True},
                )
                return

            # Deliver directly on Daphne's owning asyncio event loop (never via async_to_sync)
            stream_result = await self.stream_audio_chunks(
                chunks=prepared["chunks"],
                chunk_durations=prepared.get("chunk_durations"),
                playback_id=prepared.get("playback_id"),
                turn_number=prepared.get("turn_number"),
            )
            await sync_to_async(self._finalize_pending_audio_replay)(
                self.interview_id,
                self._connection_id,
                prepared,
                stream_result,
            )
        except asyncio.CancelledError:
            if prepared and prepared.get("status") == "prepared":
                await sync_to_async(self._finalize_pending_audio_replay)(
                    self.interview_id,
                    self._connection_id,
                    prepared,
                    {"delivered": 0, "total": len(prepared.get("chunks") or []), "interrupted": True, "failed": True},
                )
            raise
        except Exception as err:
            logger.warning("Non-fatal error replaying pending audio for interview %s: %s", self.interview_id, err)
            if prepared and prepared.get("status") == "prepared":
                try:
                    await sync_to_async(self._finalize_pending_audio_replay)(
                        self.interview_id,
                        self._connection_id,
                        prepared,
                        {"delivered": 0, "total": len(prepared.get("chunks") or []), "interrupted": False, "failed": True},
                    )
                except Exception:
                    pass

    def _prepare_pending_audio_replay(self, interview_id: str, bot_id: str, connection_id: str):
        from interviews.services.meetstream_service import TranscriptProcessingService
        return TranscriptProcessingService.prepare_pending_audio_for_reconnect(
            interview_id=interview_id,
            bot_id=bot_id,
            connection_id=connection_id,
        )

    def _finalize_pending_audio_replay(
        self,
        interview_id: str,
        connection_id: str,
        prepared: Dict[str, Any],
        stream_result: Dict[str, Any],
    ):
        from interviews.services.meetstream_service import TranscriptProcessingService
        return TranscriptProcessingService.finalize_pending_audio_replay(
            interview_id=interview_id,
            connection_id=connection_id,
            prepared=prepared,
            stream_result=stream_result,
        )

    def _record_audio_ack_and_mark_delivered(
        self,
        interview_id: str,
        playback_id: str,
        turn_number: Optional[int],
        connection_id: str,
    ) -> None:
        from interviews.models import Interview, InterviewEvent
        from interviews.services.ws_presence import PENDING_STATE_DELIVERED, mark_pending_audio_delivered

        mark_pending_audio_delivered(
            interview_id=interview_id,
            playback_id=playback_id,
            connection_id=connection_id,
            acknowledged=True,
        )
        try:
            interview = Interview.objects.filter(id=interview_id).first()
            if not interview:
                return
            InterviewEvent.objects.get_or_create(
                idempotency_key=f"audio_delivery_acknowledged_{interview_id}_{playback_id}",
                defaults={
                    "interview": interview,
                    "event_type": "audio_delivery_acknowledged",
                    "processing_status": InterviewEvent.STATUS_PROCESSED,
                    "payload": {
                        "interview_id": str(interview_id),
                        "playback_id": playback_id,
                        "turn_number": turn_number,
                        "connection_id": connection_id,
                        "delivery_state": PENDING_STATE_DELIVERED,
                        "acknowledged_at": timezone.now().isoformat(),
                    },
                },
            )
        except Exception as err:
            logger.debug("Non-fatal error recording audio_delivery_acknowledged for %s: %s", interview_id, err)

    def _is_playback_interrupted_in_db(self, interview_id: Optional[str], playback_id: Optional[str]) -> bool:
        if not interview_id or not playback_id:
            return False
        from interviews.models import InterviewEvent
        event = InterviewEvent.objects.filter(
            interview_id=interview_id,
            idempotency_key=f"playback_{interview_id}_{playback_id}",
        ).only("processing_status", "payload").first()
        if not event:
            return False
        payload = event.payload or {}
        return bool(payload.get("interrupted") or payload.get("stage") == "interrupted")

    def _mark_playback_stage(self, interview_id: Optional[str], playback_id: Optional[str], stage: str):
        if not interview_id or not playback_id:
            return
        from django.db import transaction
        from interviews.models import InterviewEvent
        with transaction.atomic():
            event = InterviewEvent.objects.select_for_update().filter(
                interview_id=interview_id,
                idempotency_key=f"playback_{interview_id}_{playback_id}",
            ).first()
            if event and event.processing_status == InterviewEvent.STATUS_PENDING:
                payload = dict(event.payload or {})
                if not payload.get("interrupted"):
                    payload["stage"] = stage
                    event.payload = payload
                    event.save(update_fields=["payload"])

    def _record_vendor_ack_telemetry(
        self,
        interview_id: str,
        playback_id: str,
        command_name: str,
        ack_status: Any,
        sent_count: int,
        failed_count: int,
    ) -> None:
        """
        Persists MeetStream command-level ACK/failure telemetry without ever claiming
        confirmed speaker playback (playback_confirmed remains False).
        """
        try:
            from django.db import transaction
            from interviews.models import InterviewEvent
            with transaction.atomic():
                evt = InterviewEvent.objects.select_for_update().filter(
                    interview_id=interview_id,
                    idempotency_key=f"playback_{interview_id}_{playback_id}",
                ).first()
                if evt:
                    payload = dict(evt.payload or {})
                    payload["vendor_ack_command"] = command_name
                    payload["last_vendor_ack_status"] = ack_status
                    payload["last_vendor_ack_at"] = timezone.now().isoformat()
                    payload["vendor_ack_sent_count"] = sent_count
                    payload["vendor_ack_failed_count"] = failed_count
                    payload["playback_confirmed"] = False
                    evt.payload = payload
                    evt.save(update_fields=["payload"])
        except Exception as err:
            logger.debug("Non-fatal error persisting vendor ACK telemetry for %s: %s", interview_id, err)

    def _record_uncorrelated_ack_telemetry(
        self,
        interview_id: str,
        bot_id: str,
        connection_id: str,
        ack_status: Any,
        active_playback_id: str,
        last_playback_id: str,
        incoming_playback_id: str,
        turn_number: Optional[int],
        chunks_sent: int,
        ack_ts: str,
    ) -> None:
        """
        Records uncorrelated transport ACK telemetry without attributing it to any
        playback_id, setting acknowledged_at, or claiming confirmed playback.
        """
        try:
            from interviews.models import Interview, InterviewEvent
            interview = Interview.objects.filter(id=interview_id).first()
            if not interview:
                return
            InterviewEvent.objects.create(
                interview=interview,
                idempotency_key=f"audio_transport_ack_uncorrelated_{interview_id}_{uuid.uuid4().hex[:10]}",
                event_type="audio_transport_ack_uncorrelated",
                processing_status=InterviewEvent.STATUS_PROCESSED,
                payload={
                    "interview_id": str(interview_id),
                    "bot_id": bot_id,
                    "connection_id": connection_id,
                    "ack_status": ack_status,
                    "active_playback_id": active_playback_id,
                    "last_playback_id": last_playback_id,
                    "incoming_playback_id": incoming_playback_id,
                    "turn_number": turn_number,
                    "chunks_sent": chunks_sent,
                    "correlated": False,
                    "duplicate": False,
                    "playback_confirmed": False,
                    "timestamp": ack_ts,
                },
            )
        except Exception as err:
            logger.debug("Non-fatal error recording uncorrelated ACK telemetry for %s: %s", interview_id, err)

    def _finalize_playback_lifecycle(
        self,
        interview_id: Optional[str],
        playback_id: Optional[str],
        turn_number: Optional[int],
        chunks_transmitted: int,
        total_chunks: int,
        interrupted: bool = False,
        failed: bool = False,
        reason: str = "",
    ):
        if not interview_id:
            return
        from interviews.services.meetstream_service import TranscriptProcessingService
        TranscriptProcessingService.finalize_playback_lifecycle(
            interview_id=interview_id,
            playback_id=playback_id,
            turn_number=turn_number,
            chunks_transmitted=chunks_transmitted,
            total_chunks=total_chunks,
            interrupted=interrupted,
            failed=failed,
            reason=reason,
        )

    async def send_audio_chunk(self, base64_pcm16: str) -> bool:
        """
        Sends documented MeetStream sendaudio command.
        Returns True if chunk was sent successfully, False otherwise.
        """
        if self._interrupted:
            logger.info("Audio chunk delivery suppressed: Playback is interrupted for interview %s", self.interview_id)
            return False

        chunk_size = len(base64_pcm16) if base64_pcm16 else 0
        cmd = {
            "command": "sendaudio",
            "bot_id": self.bot_id or "",
            "audiochunk": base64_pcm16,
            "sample_rate": 48000,
            "encoding": "pcm16",
            "channels": 1,
            "endianness": "little",
        }
        try:
            await self.send(text_data=json.dumps(cmd))
            self._record_verified_ws_activity(refresh_redis=False)
            logger.debug("Transmitted audio chunk (%d chars) to bot %s for interview %s", chunk_size, self.bot_id, self.interview_id)
            return True
        except Exception as exc:
            logger.error("Failed to transmit audio chunk to bot %s for interview %s: %s", self.bot_id, self.interview_id, str(exc))
            await self._cleanup_connection_resources(close_code=1011)
            return False

    async def interrupt_playback(self, playback_id: Optional[str] = None):
        """
        Sends documented MeetStream interrupt command to immediately clear Google Meet audio queue.
        Idempotent for duplicate interrupt triggers and scoped against stale playback IDs.
        """
        if playback_id:
            if playback_id in self._interrupted_playback_ids:
                logger.debug("Duplicate interrupt ignored for playback %s on interview %s", playback_id, self.interview_id)
                return
            self._interrupted_playback_ids.add(playback_id)
            if len(self._interrupted_playback_ids) > 50:
                self._interrupted_playback_ids = set(list(self._interrupted_playback_ids)[-25:])

        if playback_id and self._active_playback_id and playback_id != self._active_playback_id:
            logger.info(
                "Skipping active socket interrupt for stale playback %s (active=%s) on interview %s",
                playback_id, self._active_playback_id, self.interview_id
            )
            return

        if self._interrupted and self.playback_state == "INTERRUPTED":
            logger.debug("Duplicate interrupt skipped on interview %s", self.interview_id)
            return

        self._interrupted = True
        self.playback_state = "INTERRUPTED"
        self._get_interrupt_event().set()

        cmd = {
            "command": "interrupt",
            "bot_id": self.bot_id or "",
            "action": "clear_audio_queue",
        }
        try:
            await self.send(text_data=json.dumps(cmd))
            logger.info("Issued interrupt (clear_audio_queue) to bot %s for interview %s", self.bot_id, self.interview_id)
        except Exception as exc:
            logger.warning("Failed to send interrupt frame over WebSocket for interview %s: %s", self.interview_id, exc)

    def reset_interruption(self):
        self._interrupted = False
        self.playback_state = "IDLE"
        if self._interrupt_event is not None:
            self._interrupt_event.clear()

    async def stream_audio_chunks(
        self,
        chunks: List[str],
        chunk_durations: Optional[List[float]] = None,
        playback_id: Optional[str] = None,
        turn_number: Optional[int] = None,
    ) -> Dict[str, Any]:
        """
        Duration-aware monotonic deadline-paced audio transmitter.
        - Uses raw PCM chunk durations (80% pacing factor per MeetStream reference docs).
        - Never sleeps after the final chunk.
        - Wakes immediately on interruption via asyncio.Event without busy-waiting.
        - Updates speaking-state lifecycle cleanly on completion, interruption, or failure.
        """
        if not chunks or self._disconnected:
            return {"delivered": 0, "total": len(chunks) if chunks else 0, "interrupted": False, "failed": bool(self._disconnected)}

        total_chunks = len(chunks)
        if chunk_durations and len(chunk_durations) == total_chunks:
            durations = [float(d) for d in chunk_durations]
        else:
            durations = [base64_pcm16_duration_seconds(c) for c in chunks]

        # Claim playback ownership & reset prior-turn interruption state synchronously BEFORE any await
        # so an interrupt/cancel arriving during preflight DB checks is never lost or overwritten.
        self._active_playback_id = playback_id
        self._active_turn_number = turn_number
        self._last_playback_id = playback_id
        self._last_turn_number = turn_number
        self._register_playback_tracker(playback_id, turn_number)
        self.reset_interruption()
        self.playback_state = "PLAYING"

        delivered = 0
        interrupted = False
        failed = False

        try:
            # Guard against pre-interrupted playback or terminal interview before sending any chunks
            if playback_id and playback_id in self._interrupted_playback_ids:
                logger.info("Suppressing pre-interrupted playback %s for interview %s", playback_id, self.interview_id)
                return {"delivered": 0, "total": total_chunks, "interrupted": True, "failed": False}

            is_terminal, is_db_interrupted = await sync_to_async(self._preflight_stream_checks)(
                self.interview_id,
                playback_id,
            )
            if is_terminal:
                logger.info("Suppressing audio stream for terminal interview %s (playback_id=%s)", self.interview_id, playback_id)
                interrupted = True
                self.playback_state = "INTERRUPTED"
                return {"delivered": 0, "total": total_chunks, "interrupted": True, "failed": False}

            if is_db_interrupted:
                if playback_id:
                    self._interrupted_playback_ids.add(playback_id)
                logger.info("Suppressing DB-interrupted playback %s for interview %s", playback_id, self.interview_id)
                interrupted = True
                self.playback_state = "INTERRUPTED"
                return {"delivered": 0, "total": total_chunks, "interrupted": True, "failed": False}

            if self._interrupted:
                interrupted = True
                self.playback_state = "INTERRUPTED"
                return {"delivered": 0, "total": total_chunks, "interrupted": True, "failed": False}

            if playback_id:
                await sync_to_async(self._mark_playback_stage)(self.interview_id, playback_id, "transmission_started")

            logger.info(
                "Beginning duration-aware paced playback of %d audio chunks for interview %s (playback_id=%s)",
                total_chunks, self.interview_id, playback_id or "untracked"
            )

            next_send_deadline = self._monotonic_time()

            for idx, chunk in enumerate(chunks):
                if self._interrupted or (playback_id and playback_id in self._interrupted_playback_ids):
                    interrupted = True
                    logger.info("Audio streaming halted before chunk %d/%d due to interruption for interview %s", idx + 1, total_chunks, self.interview_id)
                    break

                if idx > 0:
                    wait_seconds = next_send_deadline - self._monotonic_time()
                    if wait_seconds > 0:
                        try:
                            await asyncio.wait_for(self._get_interrupt_event().wait(), timeout=wait_seconds)
                            interrupted = True
                            logger.info("Audio streaming woken & halted during pacing wait before chunk %d/%d for interview %s", idx + 1, total_chunks, self.interview_id)
                            break
                        except asyncio.TimeoutError:
                            pass

                    if self._interrupted or (playback_id and playback_id in self._interrupted_playback_ids):
                        interrupted = True
                        break

                success = await self.send_audio_chunk(chunk)
                if success:
                    delivered += 1
                    if playback_id and playback_id in self._recent_playbacks:
                        self._recent_playbacks[playback_id]["chunks_sent"] = delivered
                else:
                    if self._interrupted:
                        interrupted = True
                    else:
                        failed = True
                        logger.warning("Audio chunk %d/%d transmission failed for interview %s", idx + 1, total_chunks, self.interview_id)
                    break

                # Schedule deadline for next chunk using THIS chunk's actual PCM duration;
                # never sleep after the final chunk.
                if idx < total_chunks - 1:
                    paced_interval = max(0.0, durations[idx]) * get_audio_pacing_factor()
                    next_send_deadline = max(next_send_deadline + paced_interval, self._monotonic_time())

            if interrupted or self._interrupted:
                interrupted = True
                self.playback_state = "INTERRUPTED"
            elif failed:
                self.playback_state = "FAILED"
            else:
                self.playback_state = "COMPLETED"
                logger.info("Completed paced audio transmission (%d/%d chunks) for interview %s", delivered, total_chunks, self.interview_id)

        except asyncio.CancelledError:
            self.playback_state = "INTERRUPTED"
            if self._active_playback_id == playback_id:
                self._active_playback_id = None
                self._active_turn_number = None
            await sync_to_async(self._finalize_playback_lifecycle)(
                self.interview_id, playback_id, turn_number, delivered, total_chunks, interrupted=True, failed=False, reason="playback_cancelled"
            )
            raise
        finally:
            if self._active_playback_id == playback_id:
                self._active_playback_id = None
                self._active_turn_number = None

        await sync_to_async(self._finalize_playback_lifecycle)(
            self.interview_id,
            playback_id,
            turn_number,
            delivered,
            total_chunks,
            interrupted=interrupted,
            failed=failed,
        )
        return {
            "delivered": delivered,
            "total": total_chunks,
            "interrupted": interrupted,
            "failed": failed,
        }

    # -------------------------------------------------------------------------
    # Django Channels Group Event Handlers (Cross-Process Delivery from Celery)
    # -------------------------------------------------------------------------

    async def meetstream_audio_chunk(self, event: Dict[str, Any]):
        """
        Handles 'meetstream.audio.chunk' event broadcasted from Celery/backend workers.
        Forwards base64 PCM16 chunk to MeetStream bot via send_audio_chunk.
        """
        chunk = event.get("chunk")
        if not chunk:
            return

        chunk_index = event.get("chunk_index", 0)
        total_chunks = event.get("total_chunks", 1)
        self.playback_state = "PLAYING"

        success = await self.send_audio_chunk(chunk)
        if success and chunk_index == total_chunks - 1 and not self._interrupted:
            self.playback_state = "COMPLETED"
            logger.info("Delivered final audio chunk (%d/%d) via Channels group for interview %s", total_chunks, total_chunks, self.interview_id)

    async def meetstream_audio_stream(self, event: Dict[str, Any]):
        """
        Handles 'meetstream.audio.stream' event containing an array of chunks.
        Launches non-blocking paced background playback task so incoming interrupt
        events and WebSocket control acknowledgements continue to be dispatched immediately.
        """
        chunks = event.get("chunks", [])
        if not chunks or self._disconnected:
            return

        chunk_durations = event.get("chunk_durations")
        playback_id = event.get("playback_id")
        turn_number = event.get("turn_number")

        if await sync_to_async(self._is_interview_terminal_in_db)(self.interview_id):
            logger.info("Discarding audio stream event (%s) for already-terminal interview %s", playback_id, self.interview_id)
            return

        # Pre-interrupt check before cancelling or starting
        if playback_id and (
            playback_id in self._interrupted_playback_ids
            or await sync_to_async(self._is_playback_interrupted_in_db)(self.interview_id, playback_id)
        ):
            self._interrupted_playback_ids.add(playback_id)
            logger.info("Discarding stale pre-interrupted stream event (%s) for interview %s", playback_id, self.interview_id)
            return

        # Cancel any prior still-running playback task cleanly before starting the new turn
        if self._playback_task and not self._playback_task.done():
            self._interrupted = True
            self._get_interrupt_event().set()
            self._playback_task.cancel()
            try:
                await self._playback_task
            except asyncio.CancelledError:
                pass
            except Exception as exc:
                logger.warning("Previous playback task exited with error for interview %s: %s", self.interview_id, exc)

        self._playback_task = asyncio.create_task(
            self.stream_audio_chunks(
                chunks=chunks,
                chunk_durations=chunk_durations,
                playback_id=playback_id,
                turn_number=turn_number,
            )
        )

    async def meetstream_audio_interrupt(self, event: Dict[str, Any]):
        """
        Handles 'meetstream.audio.interrupt' event to halt playback immediately.
        """
        playback_id = event.get("playback_id")
        logger.info("Received cross-process interrupt event for interview %s (playback_id=%s)", self.interview_id, playback_id or "any")
        await self.interrupt_playback(playback_id=playback_id)

    async def meetstream_diagnostic_ping(self, event: Dict[str, Any]):
        """
        Diagnostic handler: verifies cross-process Channels delivery through real Redis/Memurai.
        Forwards a diagnostic pong frame back to the connected client.
        """
        payload = event.get("payload", {})
        sender_pid = event.get("sender_pid")
        logger.info(
            "Received diagnostic ping event from PID %s for interview %s in group %s",
            sender_pid, self.interview_id, self.group_name
        )
        response_msg = {
            "type": "diagnostic_pong",
            "interview_id": self.interview_id,
            "group_name": self.group_name,
            "sender_pid": sender_pid,
            "receiver_pid": os.getpid(),
            "payload": payload,
            "timestamp": timezone.now().isoformat(),
        }
        await self.send(text_data=json.dumps(response_msg))
