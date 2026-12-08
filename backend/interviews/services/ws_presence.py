import json
import logging
import time
from typing import Any, Dict, Optional

from django.conf import settings

logger = logging.getLogger(__name__)

_PRESENCE_PREFIX = "meetstream:ws_presence:"

_REFRESH_IF_OWNER_LUA = """
local raw = redis.call('GET', KEYS[1])
if not raw then
    return 0
end
local sep = string.find(raw, '|', 1, true)
if not sep or string.sub(raw, 1, sep - 1) ~= ARGV[1] then
    return 0
end
redis.call('SET', KEYS[1], ARGV[2], 'EX', tonumber(ARGV[3]))
return 1
"""

_DELETE_IF_OWNER_LUA = """
local raw = redis.call('GET', KEYS[1])
if not raw then
    return 0
end
local sep = string.find(raw, '|', 1, true)
if not sep or string.sub(raw, 1, sep - 1) ~= ARGV[1] then
    return 0
end
return redis.call('DEL', KEYS[1])
"""


def get_presence_key(interview_id: str) -> str:
    return f"{_PRESENCE_PREFIX}{interview_id}"


def get_presence_ttl_seconds() -> int:
    raw = getattr(settings, "MEETSTREAM_WS_PRESENCE_TTL_SECONDS", 20)
    try:
        ttl = int(round(float(raw)))
    except (TypeError, ValueError):
        ttl = 20
    return max(2, ttl)


def get_heartbeat_interval_seconds() -> float:
    ttl = get_presence_ttl_seconds()
    default_interval = min(max(ttl / 3.0, 0.5), 6.0)
    raw = getattr(settings, "MEETSTREAM_WS_HEARTBEAT_INTERVAL_SECONDS", default_interval)
    try:
        interval = float(raw)
    except (TypeError, ValueError):
        interval = default_interval
    # Ensure heartbeat fires more than once within TTL, while supporting tight test overrides
    if interval <= 0:
        return default_interval
    return min(interval, max(ttl / 2.0, 0.1))


def get_max_idle_refresh_seconds() -> float:
    """Returns optional max unverified idle refresh cap in seconds (<= 0 disables forced idle disconnect)."""
    raw = getattr(settings, "MEETSTREAM_WS_MAX_IDLE_REFRESH_SECONDS", 0.0)
    try:
        val = float(raw)
    except (TypeError, ValueError):
        val = 0.0
    return val if val > 0 else 0.0


def _open_redis_client():
    import redis as redis_lib

    redis_url = getattr(settings, "REDIS_URL", "redis://localhost:6379/0")
    return redis_lib.Redis.from_url(
        redis_url,
        socket_connect_timeout=2.0,
        socket_timeout=2.0,
    )


def _close_redis_client(client) -> None:
    if client is not None:
        try:
            client.close()
        except Exception:
            pass


def _encode_presence_value(
    interview_id: str,
    connection_id: str,
    channel_name: str,
    bot_id: Optional[str],
    connected_at: float,
    last_activity_at: float,
) -> str:
    now = time.time()
    payload = {
        "interview_id": str(interview_id),
        "connection_id": str(connection_id),
        "channel_name": str(channel_name),
        "bot_id": str(bot_id or ""),
        "connected_at": connected_at,
        "last_heartbeat_at": now,
        "last_activity_at": last_activity_at,
    }
    return f"{connection_id}|{json.dumps(payload, separators=(',', ':'))}"


def parse_presence_value(raw_value: Any) -> Optional[Dict[str, Any]]:
    if raw_value is None:
        return None
    if isinstance(raw_value, bytes):
        try:
            raw_text = raw_value.decode("utf-8")
        except UnicodeDecodeError:
            return None
    elif isinstance(raw_value, str):
        raw_text = raw_value
    else:
        return None

    raw_text = raw_text.strip()
    if not raw_text:
        return None

    json_part = raw_text
    prefix_conn_id = None
    if not raw_text.startswith("{") and "|" in raw_text:
        prefix_conn_id, json_part = raw_text.split("|", 1)

    try:
        parsed = json.loads(json_part)
    except Exception:
        return None

    if not isinstance(parsed, dict):
        return None
    channel_name = parsed.get("channel_name")
    connection_id = parsed.get("connection_id") or prefix_conn_id
    if not isinstance(channel_name, str) or not channel_name.strip():
        return None
    if not isinstance(connection_id, str) or not connection_id.strip():
        return None
    parsed["channel_name"] = channel_name.strip()
    parsed["connection_id"] = connection_id.strip()
    return parsed


def register_ws_presence(
    interview_id: str,
    connection_id: str,
    channel_name: str,
    bot_id: Optional[str] = None,
    connected_at: Optional[float] = None,
    last_activity_at: Optional[float] = None,
) -> bool:
    """Stores the active consumer's Redis presence key with a short bounded TTL."""
    if not interview_id or not connection_id or not channel_name:
        return False

    now = time.time()
    conn_ts = connected_at if connected_at is not None else now
    act_ts = last_activity_at if last_activity_at is not None else now
    ttl = get_presence_ttl_seconds()
    key = get_presence_key(interview_id)
    value = _encode_presence_value(
        interview_id=interview_id,
        connection_id=connection_id,
        channel_name=channel_name,
        bot_id=bot_id,
        connected_at=conn_ts,
        last_activity_at=act_ts,
    )

    client = None
    try:
        client = _open_redis_client()
        client.set(key, value, ex=ttl)
        return True
    except Exception as err:
        logger.warning("Failed to register Redis WebSocket presence for interview %s: %s", interview_id, err)
        return False
    finally:
        _close_redis_client(client)


def refresh_ws_presence(
    interview_id: str,
    connection_id: str,
    channel_name: str,
    bot_id: Optional[str] = None,
    connected_at: Optional[float] = None,
    last_activity_at: Optional[float] = None,
) -> bool:
    """
    Atomically refreshes the Redis presence key ONLY if this consumer still owns it.
    Returns False if expired, deleted, or superseded by a newer connection.
    """
    if not interview_id or not connection_id or not channel_name:
        return False

    now = time.time()
    conn_ts = connected_at if connected_at is not None else now
    act_ts = last_activity_at if last_activity_at is not None else now
    ttl = get_presence_ttl_seconds()
    key = get_presence_key(interview_id)
    value = _encode_presence_value(
        interview_id=interview_id,
        connection_id=connection_id,
        channel_name=channel_name,
        bot_id=bot_id,
        connected_at=conn_ts,
        last_activity_at=act_ts,
    )

    client = None
    try:
        client = _open_redis_client()
        res = client.eval(_REFRESH_IF_OWNER_LUA, 1, key, connection_id, value, str(ttl))
        return int(res or 0) == 1
    except Exception as err:
        logger.warning("Failed to refresh Redis WebSocket presence for interview %s: %s", interview_id, err)
        return False
    finally:
        _close_redis_client(client)


def remove_ws_presence_if_owner(interview_id: str, connection_id: str) -> bool:
    """Atomically deletes the Redis presence key ONLY if owned by connection_id."""
    if not interview_id or not connection_id:
        return False

    key = get_presence_key(interview_id)
    client = None
    try:
        client = _open_redis_client()
        res = client.eval(_DELETE_IF_OWNER_LUA, 1, key, connection_id)
        return int(res or 0) == 1
    except Exception as err:
        logger.warning("Failed to remove Redis WebSocket presence for interview %s: %s", interview_id, err)
        return False
    finally:
        _close_redis_client(client)


def clear_ws_presence_and_group(interview_id: str, channel_layer: Any = None) -> int:
    """Unconditionally removes Redis presence and any Redis group entries for an interview."""
    if not interview_id:
        return 0

    if channel_layer is None:
        from channels.layers import get_channel_layer
        channel_layer = get_channel_layer()

    cleaned = 0
    client = None
    try:
        client = _open_redis_client()
        client.delete(get_presence_key(interview_id))
        if channel_layer and hasattr(channel_layer, "_group_key"):
            group_name = f"meetstream_bridge_{interview_id}"
            group_redis_key = channel_layer._group_key(group_name)
            cleaned = int(client.zcard(group_redis_key) or 0)
            if cleaned > 0:
                client.delete(group_redis_key)
    except Exception as err:
        logger.warning("Error clearing Redis WebSocket presence/group for interview %s: %s", interview_id, err)
    finally:
        _close_redis_client(client)
    return cleaned


def remove_channel_from_redis_group(
    interview_id: str,
    channel_name: str,
    channel_layer: Any = None,
) -> bool:
    """Direct Redis fallback to remove a specific channel_name from the bridge group."""
    if not interview_id or not channel_name:
        return False

    if channel_layer is None:
        from channels.layers import get_channel_layer
        channel_layer = get_channel_layer()

    if not channel_layer or not hasattr(channel_layer, "_group_key"):
        return False

    client = None
    try:
        client = _open_redis_client()
        group_redis_key = channel_layer._group_key(f"meetstream_bridge_{interview_id}")
        client.zrem(group_redis_key, channel_name)
        return True
    except Exception as err:
        logger.warning("Direct Redis group ZREM failed for interview %s: %s", interview_id, err)
        return False
    finally:
        _close_redis_client(client)


def verify_active_ws_presence(
    interview_id: str,
    channel_layer: Any = None,
    cleanup_stale: bool = True,
) -> Dict[str, Any]:
    """
    Validates that a genuinely live WebSocket consumer exists before trusting Channels
    delivery. When backed by RedisChannelLayer, requires BOTH:
      1. Valid non-expired presence key in Redis (short TTL refreshed by live heartbeat).
      2. Non-expired membership for that exact channel_name in the Redis group ZSET.
    Automatically purges stale Redis group entries lacking live presence.
    """
    if not interview_id:
        return {"active": False, "reason": "missing_interview_id", "stale_detected": False, "cleaned_stale_members": 0}

    if channel_layer is None:
        from channels.layers import get_channel_layer
        channel_layer = get_channel_layer()

    if not channel_layer:
        return {"active": False, "reason": "no_channel_layer", "stale_detected": False, "cleaned_stale_members": 0}

    group_name = f"meetstream_bridge_{interview_id}"

    # Compatibility path for InMemoryChannelLayer or unit test channel-layer mocks with a .groups dict
    groups = getattr(channel_layer, "groups", None)
    if isinstance(groups, dict):
        members = groups.get(group_name)
        if members:
            return {"active": True, "reason": "ok_inmemory", "stale_detected": False, "cleaned_stale_members": 0}
        return {"active": False, "reason": "no_group_members", "stale_detected": False, "cleaned_stale_members": 0}

    if not hasattr(channel_layer, "_group_key"):
        return {"active": False, "reason": "unsupported_channel_layer", "stale_detected": False, "cleaned_stale_members": 0}

    client = None
    try:
        client = _open_redis_client()
        presence_key = get_presence_key(interview_id)
        group_redis_key = channel_layer._group_key(group_name)

        group_expiry = getattr(channel_layer, "group_expiry", 86400)
        try:
            min_score = time.time() - float(group_expiry)
        except (TypeError, ValueError):
            min_score = time.time() - 86400.0

        member_count = int(client.zcount(group_redis_key, min_score, "+inf") or 0)
        raw_presence = client.get(presence_key)
        presence = parse_presence_value(raw_presence)

        if not presence:
            stale_count = int(client.zcard(group_redis_key) or 0)
            cleaned = 0
            if cleanup_stale and stale_count > 0:
                client.delete(group_redis_key)
                cleaned = stale_count
                logger.warning(
                    "Cleaned %d stale Redis group member(s) for interview %s after WebSocket presence expired/missing.",
                    cleaned, interview_id,
                )
            return {
                "active": False,
                "reason": "missing_or_expired_presence",
                "stale_detected": stale_count > 0 or member_count > 0,
                "cleaned_stale_members": cleaned,
            }

        live_channel = presence["channel_name"]
        conn_id = presence["connection_id"]

        if member_count <= 0:
            if cleanup_stale:
                remove_ws_presence_if_owner(interview_id, conn_id)
            return {
                "active": False,
                "reason": "no_group_members",
                "stale_detected": True,
                "cleaned_stale_members": 0,
            }

        raw_score = client.zscore(group_redis_key, live_channel)
        if raw_score is None:
            # Handle explicit mock setups cleanly only if zscore returned None on real bytes vs missing
            cleaned = 0
            if cleanup_stale:
                remove_ws_presence_if_owner(interview_id, conn_id)
                stale_count = int(client.zcard(group_redis_key) or 0)
                if stale_count > 0:
                    client.delete(group_redis_key)
                    cleaned = stale_count
            return {
                "active": False,
                "reason": "channel_not_in_group",
                "stale_detected": True,
                "cleaned_stale_members": cleaned,
            }

        try:
            score_val = float(raw_score)
        except (TypeError, ValueError):
            score_val = min_score

        if score_val < min_score:
            cleaned = 0
            if cleanup_stale:
                remove_ws_presence_if_owner(interview_id, conn_id)
                stale_count = int(client.zcard(group_redis_key) or 0)
                if stale_count > 0:
                    client.delete(group_redis_key)
                    cleaned = stale_count
            return {
                "active": False,
                "reason": "channel_membership_expired",
                "stale_detected": True,
                "cleaned_stale_members": cleaned,
            }

        # Prune any extra orphan channel entries besides the current live_channel
        if cleanup_stale and member_count > 1:
            try:
                all_members = client.zrange(group_redis_key, 0, -1) or []
                live_bytes = live_channel.encode("utf-8")
                stale_others = [
                    m for m in all_members
                    if m != live_channel and m != live_bytes
                ]
                if stale_others:
                    client.zrem(group_redis_key, *stale_others)
                    logger.info(
                        "Pruned %d orphan channel(s) alongside active consumer %s for interview %s",
                        len(stale_others), live_channel, interview_id,
                    )
            except Exception as prune_err:
                logger.debug("Non-fatal error pruning extra channels for interview %s: %s", interview_id, prune_err)

        return {
            "active": True,
            "reason": "ok",
            "channel_name": live_channel,
            "connection_id": conn_id,
            "stale_detected": False,
            "cleaned_stale_members": 0,
        }
    except Exception as err:
        logger.warning("Redis WebSocket liveness verification failed for interview %s: %s", interview_id, err)
        return {
            "active": False,
            "reason": "redis_verification_error",
            "stale_detected": False,
            "cleaned_stale_members": 0,
        }
    finally:
        _close_redis_client(client)


# ---------------------------------------------------------------------------
# Phase 2: Pending AI Audio Storage & Atomic Delivery State Machine
# ---------------------------------------------------------------------------

PENDING_STATE_PENDING = "PENDING"
PENDING_STATE_DELIVERING = "DELIVERING"
PENDING_STATE_DELIVERED = "DELIVERED"
PENDING_STATE_EXPIRED = "EXPIRED"
PENDING_STATE_SUPERSEDED = "SUPERSEDED"

_PENDING_AUDIO_PREFIX = "meetstream:pending_audio:"
_PENDING_AUDIO_IDX_PREFIX = "meetstream:pending_audio_idx:"


def get_pending_audio_ttl_seconds() -> int:
    raw = getattr(settings, "MEETSTREAM_PENDING_AUDIO_TTL_SECONDS", 180)
    try:
        ttl = int(round(float(raw)))
    except (TypeError, ValueError):
        ttl = 180
    return max(10, ttl)


def get_pending_audio_max_bytes() -> int:
    raw = getattr(settings, "MEETSTREAM_PENDING_AUDIO_MAX_BYTES", 2 * 1024 * 1024)
    try:
        val = int(raw)
    except (TypeError, ValueError):
        val = 2 * 1024 * 1024
    return max(1024, val)


def get_pending_audio_max_retries() -> int:
    raw = getattr(settings, "MEETSTREAM_PENDING_AUDIO_MAX_RETRIES", 3)
    try:
        val = int(raw)
    except (TypeError, ValueError):
        val = 3
    return max(1, val)


def get_pending_audio_key(interview_id: str, playback_id: str) -> str:
    return f"{_PENDING_AUDIO_PREFIX}{interview_id}:{playback_id}"


def get_pending_audio_index_key(interview_id: str) -> str:
    return f"{_PENDING_AUDIO_IDX_PREFIX}{interview_id}"


_CLAIM_PENDING_AUDIO_LUA = """
local raw = redis.call('GET', KEYS[1])
if not raw then
    return nil
end
local ok, rec = pcall(cjson.decode, raw)
if not ok or type(rec) ~= 'table' then
    return nil
end
local now_epoch = tonumber(ARGV[1])
if rec['delivery_state'] ~= 'PENDING' then
    return nil
end
if rec['expires_at_epoch'] and now_epoch >= tonumber(rec['expires_at_epoch']) then
    rec['delivery_state'] = 'EXPIRED'
    rec['failure_reason'] = 'expired_before_claim'
    redis.call('SET', KEYS[1], cjson.encode(rec), 'EX', 60)
    return nil
end
local retries = tonumber(rec['retry_count'] or 0)
local max_retries = tonumber(rec['max_retries'] or 3)
if retries >= max_retries then
    rec['delivery_state'] = 'EXPIRED'
    rec['failure_reason'] = 'max_retries_exceeded'
    redis.call('SET', KEYS[1], cjson.encode(rec), 'EX', 60)
    return nil
end
rec['delivery_state'] = 'DELIVERING'
rec['retry_count'] = retries + 1
rec['last_delivery_attempt_at'] = ARGV[2]
rec['connection_id'] = ARGV[3]
local ttl = redis.call('TTL', KEYS[1])
if ttl < 30 then ttl = 60 end
local encoded = cjson.encode(rec)
redis.call('SET', KEYS[1], encoded, 'EX', ttl)
return encoded
"""

_RELEASE_PENDING_AUDIO_LUA = """
local raw = redis.call('GET', KEYS[1])
if not raw then
    return 0
end
local ok, rec = pcall(cjson.decode, raw)
if not ok or type(rec) ~= 'table' then
    return 0
end
if rec['delivery_state'] ~= 'DELIVERING' then
    return 0
end
if ARGV[1] ~= '' and rec['connection_id'] ~= ARGV[1] then
    return 0
end
local now_epoch = tonumber(ARGV[2])
local retries = tonumber(rec['retry_count'] or 0)
local max_retries = tonumber(rec['max_retries'] or 3)
if (rec['expires_at_epoch'] and now_epoch >= tonumber(rec['expires_at_epoch'])) or retries >= max_retries then
    rec['delivery_state'] = 'EXPIRED'
    rec['failure_reason'] = ARGV[3] ~= '' and ARGV[3] or 'max_retries_or_expired'
    redis.call('SET', KEYS[1], cjson.encode(rec), 'EX', 60)
    return 2
end
rec['delivery_state'] = 'PENDING'
rec['failure_reason'] = ARGV[3]
local ttl = redis.call('TTL', KEYS[1])
if ttl < 15 then ttl = 30 end
redis.call('SET', KEYS[1], cjson.encode(rec), 'EX', ttl)
return 1
"""

_MARK_PENDING_DELIVERED_LUA = """
local raw = redis.call('GET', KEYS[1])
if not raw then
    return 0
end
local ok, rec = pcall(cjson.decode, raw)
if not ok or type(rec) ~= 'table' then
    return 0
end
if rec['delivery_state'] == 'DELIVERED' then
    if ARGV[1] ~= '' and (not rec['acknowledged_at'] or rec['acknowledged_at'] == cjson.null or rec['acknowledged_at'] == '') then
        rec['acknowledged_at'] = ARGV[1]
        redis.call('SET', KEYS[1], cjson.encode(rec), 'EX', 120)
        return 2
    end
    return 1
end
rec['delivery_state'] = 'DELIVERED'
if ARGV[1] ~= '' then
    rec['acknowledged_at'] = ARGV[1]
end
if ARGV[2] ~= '' then
    rec['connection_id'] = ARGV[2]
end
rec['failure_reason'] = ''
redis.call('SET', KEYS[1], cjson.encode(rec), 'EX', 120)
return 1
"""


def store_pending_audio(
    interview_id: str,
    playback_id: str,
    audio_bytes: bytes,
    turn_number: Optional[int] = None,
    question_id: Optional[int] = None,
    ai_text: str = "",
    candidate_entry_id: Optional[int] = None,
    coalesced_entry_ids: Optional[list] = None,
    failure_reason: str = "websocket_unavailable",
) -> Dict[str, Any]:
    """
    Stores generated AI audio safely in Redis under a unique per-playback key without
    overwriting other pending playbacks or exceeding configured size/TTL limits.
    """
    import base64
    from datetime import datetime, timezone as dt_timezone

    if not interview_id or not playback_id or not audio_bytes:
        return {"stored": False, "reason": "invalid_arguments"}

    max_bytes = get_pending_audio_max_bytes()
    if len(audio_bytes) > max_bytes:
        logger.warning(
            "Pending audio exceeds max size (%d > %d bytes) for interview %s playback %s; skipping store.",
            len(audio_bytes), max_bytes, interview_id, playback_id,
        )
        return {"stored": False, "reason": "audio_size_limit_exceeded"}

    ttl = get_pending_audio_ttl_seconds()
    now_epoch = time.time()
    expires_epoch = now_epoch + ttl
    created_iso = datetime.fromtimestamp(now_epoch, tz=dt_timezone.utc).isoformat()
    expires_iso = datetime.fromtimestamp(expires_epoch, tz=dt_timezone.utc).isoformat()

    record = {
        "playback_id": str(playback_id),
        "interview_id": str(interview_id),
        "turn_number": turn_number,
        "question_id": question_id,
        "ai_text": (ai_text or "")[:2000],
        "audio_b64": base64.b64encode(audio_bytes).decode("ascii"),
        "audio_size_bytes": len(audio_bytes),
        "created_at": created_iso,
        "created_at_epoch": now_epoch,
        "expires_at": expires_iso,
        "expires_at_epoch": expires_epoch,
        "delivery_state": PENDING_STATE_PENDING,
        "retry_count": 0,
        "max_retries": get_pending_audio_max_retries(),
        "last_delivery_attempt_at": None,
        "acknowledged_at": None,
        "connection_id": "",
        "failure_reason": failure_reason,
        "candidate_entry_id": candidate_entry_id,
        "coalesced_entry_ids": list(coalesced_entry_ids or []),
    }

    key = get_pending_audio_key(interview_id, playback_id)
    idx_key = get_pending_audio_index_key(interview_id)
    client = None
    try:
        client = _open_redis_client()
        created = client.set(key, json.dumps(record, separators=(",", ":")), ex=ttl, nx=True)
        if not created:
            return {"stored": False, "reason": "already_exists", "playback_id": playback_id}
        client.sadd(idx_key, str(playback_id))
        client.expire(idx_key, ttl + 60)
        return {"stored": True, "reason": "ok", "playback_id": playback_id, "expires_at": expires_iso}
    except Exception as err:
        logger.warning("Failed to store pending audio in Redis for interview %s playback %s: %s", interview_id, playback_id, err)
        return {"stored": False, "reason": "redis_error"}
    finally:
        _close_redis_client(client)


def list_pending_audio_records(interview_id: str) -> list:
    """Returns pending audio records for interview_id ordered by (turn_number, created_at_epoch)."""
    if not interview_id:
        return []
    idx_key = get_pending_audio_index_key(interview_id)
    client = None
    records = []
    try:
        client = _open_redis_client()
        playback_ids = client.smembers(idx_key) or set()
        stale_ids = []
        for raw_pid in playback_ids:
            pid = raw_pid.decode("utf-8") if isinstance(raw_pid, bytes) else str(raw_pid)
            raw_rec = client.get(get_pending_audio_key(interview_id, pid))
            if not raw_rec:
                stale_ids.append(pid)
                continue
            try:
                rec = json.loads(raw_rec.decode("utf-8") if isinstance(raw_rec, bytes) else raw_rec)
                if isinstance(rec, dict):
                    records.append(rec)
            except Exception:
                stale_ids.append(pid)
        if stale_ids:
            try:
                client.srem(idx_key, *stale_ids)
            except Exception:
                pass
        records.sort(key=lambda r: (int(r.get("turn_number") or 0), float(r.get("created_at_epoch") or 0.0)))
        return records
    except Exception as err:
        logger.warning("Failed to list pending audio records for interview %s: %s", interview_id, err)
        return []
    finally:
        _close_redis_client(client)


def get_pending_audio_record(interview_id: str, playback_id: str) -> Optional[Dict[str, Any]]:
    if not interview_id or not playback_id:
        return None
    client = None
    try:
        client = _open_redis_client()
        raw_rec = client.get(get_pending_audio_key(interview_id, playback_id))
        if not raw_rec:
            return None
        return json.loads(raw_rec.decode("utf-8") if isinstance(raw_rec, bytes) else raw_rec)
    except Exception as err:
        logger.warning("Failed to get pending audio record %s/%s: %s", interview_id, playback_id, err)
        return None
    finally:
        _close_redis_client(client)


def claim_pending_audio_for_delivery(interview_id: str, playback_id: str, connection_id: str) -> Optional[Dict[str, Any]]:
    """Atomically transitions PENDING -> DELIVERING for a single connection_id."""
    if not interview_id or not playback_id or not connection_id:
        return None
    from datetime import datetime, timezone as dt_timezone

    now_epoch = time.time()
    now_iso = datetime.fromtimestamp(now_epoch, tz=dt_timezone.utc).isoformat()
    key = get_pending_audio_key(interview_id, playback_id)
    client = None
    try:
        client = _open_redis_client()
        res = client.eval(_CLAIM_PENDING_AUDIO_LUA, 1, key, str(now_epoch), now_iso, str(connection_id))
        if not res:
            return None
        raw_text = res.decode("utf-8") if isinstance(res, bytes) else str(res)
        return json.loads(raw_text)
    except Exception as err:
        logger.warning("Failed to claim pending audio %s/%s: %s", interview_id, playback_id, err)
        return None
    finally:
        _close_redis_client(client)


def release_pending_audio_on_failure(
    interview_id: str,
    playback_id: str,
    connection_id: str = "",
    failure_reason: str = "delivery_failed",
) -> int:
    """Atomically transitions DELIVERING -> PENDING (or EXPIRED if max_retries/TTL hit)."""
    if not interview_id or not playback_id:
        return 0
    key = get_pending_audio_key(interview_id, playback_id)
    client = None
    try:
        client = _open_redis_client()
        res = client.eval(_RELEASE_PENDING_AUDIO_LUA, 1, key, str(connection_id or ""), str(time.time()), str(failure_reason or ""))
        return int(res or 0)
    except Exception as err:
        logger.warning("Failed to release pending audio %s/%s: %s", interview_id, playback_id, err)
        return 0
    finally:
        _close_redis_client(client)


def mark_pending_audio_delivered(
    interview_id: str,
    playback_id: str,
    connection_id: str = "",
    acknowledged: bool = False,
) -> int:
    """Atomically marks a pending audio record DELIVERED (idempotent for duplicate ACKs)."""
    if not interview_id or not playback_id:
        return 0
    from datetime import datetime, timezone as dt_timezone

    ack_iso = datetime.now(tz=dt_timezone.utc).isoformat() if acknowledged else ""
    key = get_pending_audio_key(interview_id, playback_id)
    idx_key = get_pending_audio_index_key(interview_id)
    client = None
    try:
        client = _open_redis_client()
        res = client.eval(_MARK_PENDING_DELIVERED_LUA, 1, key, ack_iso, str(connection_id or ""))
        client.srem(idx_key, str(playback_id))
        return int(res or 0)
    except Exception as err:
        logger.warning("Failed to mark pending audio delivered %s/%s: %s", interview_id, playback_id, err)
        return 0
    finally:
        _close_redis_client(client)


_MARK_PENDING_TERMINAL_LUA = """
local raw = redis.call('GET', KEYS[1])
if not raw then
    return 0
end
local ok, rec = pcall(cjson.decode, raw)
if not ok or type(rec) ~= 'table' then
    return 0
end
if rec['delivery_state'] == 'DELIVERED' then
    return 0
end
rec['delivery_state'] = ARGV[1]
rec['failure_reason'] = ARGV[2]
redis.call('SET', KEYS[1], cjson.encode(rec), 'EX', 60)
return 1
"""


def mark_pending_audio_terminal(
    interview_id: str,
    playback_id: str,
    new_state: str,
    reason: str = "",
) -> bool:
    """Atomically marks a pending audio record as EXPIRED or SUPERSEDED and removes it from active index."""
    if not interview_id or not playback_id or new_state not in (PENDING_STATE_EXPIRED, PENDING_STATE_SUPERSEDED):
        return False
    key = get_pending_audio_key(interview_id, playback_id)
    idx_key = get_pending_audio_index_key(interview_id)
    client = None
    try:
        client = _open_redis_client()
        res = client.eval(_MARK_PENDING_TERMINAL_LUA, 1, key, str(new_state), str(reason or ""))
        client.srem(idx_key, str(playback_id))
        return int(res or 0) == 1
    except Exception as err:
        logger.warning("Failed to mark pending audio terminal %s/%s: %s", interview_id, playback_id, err)
        return False
    finally:
        _close_redis_client(client)
