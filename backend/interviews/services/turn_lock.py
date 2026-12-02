import logging
import threading
import uuid
from typing import Dict, Optional

from django.conf import settings

logger = logging.getLogger(__name__)

_LOCK_PREFIX = "meetstream:turn_lock:"
_LOCAL_LOCKS_GUARD = threading.Lock()
_LOCAL_LOCKS: Dict[str, threading.Lock] = {}

_RELEASE_IF_OWNER_LUA = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
    return redis.call('DEL', KEYS[1])
end
return 0
"""

_EXTEND_IF_OWNER_LUA = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
    return redis.call('EXPIRE', KEYS[1], tonumber(ARGV[2]))
end
return 0
"""


class TurnLockUnavailableError(Exception):
    """Raised when the distributed Redis lock backend is unavailable."""
    pass


def get_turn_lock_key(interview_id: str) -> str:
    return f"{_LOCK_PREFIX}{interview_id}"


def get_turn_lock_ttl_seconds() -> int:
    raw = getattr(settings, "MEETSTREAM_TURN_LOCK_TTL_SECONDS", 75)
    try:
        ttl = int(round(float(raw)))
    except (TypeError, ValueError):
        ttl = 75
    return max(5, ttl)


def _get_local_lock(interview_id: str) -> threading.Lock:
    with _LOCAL_LOCKS_GUARD:
        lock = _LOCAL_LOCKS.get(interview_id)
        if lock is None:
            lock = threading.Lock()
            _LOCAL_LOCKS[interview_id] = lock
        return lock


def _open_redis():
    import redis as redis_lib

    redis_url = getattr(settings, "REDIS_URL", "redis://localhost:6379/0")
    return redis_lib.Redis.from_url(
        redis_url,
        socket_connect_timeout=2.0,
        socket_timeout=2.0,
    )


class InterviewTurnLock:
    """
    Distributed per-interview turn serialization lock backed by Redis SET NX EX
    with unique owner token, Lua compare-and-release, and optional lease renewal.

    When Redis is unavailable and require_redis=True (default), refuses to silently
    claim cross-process serialization via a process-local lock and raises
    TurnLockUnavailableError so callers can defer/fail safely.
    """

    def __init__(
        self,
        interview_id: str,
        ttl_seconds: Optional[int] = None,
        require_redis: Optional[bool] = None,
    ):
        self.interview_id = str(interview_id)
        self.key = get_turn_lock_key(self.interview_id)
        self.ttl_seconds = ttl_seconds if ttl_seconds is not None else get_turn_lock_ttl_seconds()
        if require_redis is None:
            require_redis = bool(getattr(settings, "MEETSTREAM_TURN_LOCK_REQUIRE_REDIS", True))
        self.require_redis = require_redis
        self.owner_token = uuid.uuid4().hex
        self.acquired = False
        self.lock_mode = "unacquired"
        self._used_local_fallback = False
        self._renew_stop_event: Optional[threading.Event] = None
        self._renew_thread: Optional[threading.Thread] = None

    def acquire(self) -> bool:
        if self.acquired:
            return True

        client = None
        try:
            client = _open_redis()
            ok = bool(client.set(self.key, self.owner_token, nx=True, ex=max(1, int(self.ttl_seconds))))
            if ok:
                self.acquired = True
                self.lock_mode = "redis_distributed"
                return True
            self.lock_mode = "redis_contended"
            return False
        except Exception as err:
            if self.require_redis:
                self.lock_mode = "redis_unavailable"
                logger.error(
                    "Distributed Redis turn lock unavailable for interview %s (%s); refusing silent local-lock fallback.",
                    self.interview_id, err,
                )
                raise TurnLockUnavailableError(f"Redis turn lock unavailable: {err}") from err

            logger.warning(
                "Redis turn lock unavailable for %s (%s); using process-local lock (require_redis=False).",
                self.interview_id, err,
            )
            local_lock = _get_local_lock(self.interview_id)
            if local_lock.acquire(blocking=False):
                self._used_local_fallback = True
                self.acquired = True
                self.lock_mode = "local_thread_only"
                return True
            self.lock_mode = "local_contended"
            return False
        finally:
            if client is not None:
                try:
                    client.close()
                except Exception:
                    pass

    def is_owned(self) -> bool:
        if not self.acquired:
            return False
        if self._used_local_fallback:
            return True
        client = None
        try:
            client = _open_redis()
            val = client.get(self.key)
            if isinstance(val, bytes):
                val = val.decode("utf-8", errors="ignore")
            return val == self.owner_token
        except Exception:
            return False
        finally:
            if client is not None:
                try:
                    client.close()
                except Exception:
                    pass

    def extend(self, ttl_seconds: Optional[int] = None) -> bool:
        if not self.acquired or self._used_local_fallback:
            return self.acquired
        ttl = ttl_seconds if ttl_seconds is not None else self.ttl_seconds
        client = None
        try:
            client = _open_redis()
            res = client.eval(_EXTEND_IF_OWNER_LUA, 1, self.key, self.owner_token, str(max(1, int(ttl))))
            return int(res or 0) == 1
        except Exception as err:
            logger.warning("Failed extending Redis turn lock for interview %s: %s", self.interview_id, err)
            return False
        finally:
            if client is not None:
                try:
                    client.close()
                except Exception:
                    pass

    def start_renewal(self, interval_seconds: Optional[float] = None) -> None:
        """Starts a background daemon thread renewing the lock lease while work is active."""
        if not self.acquired or self._used_local_fallback:
            return
        if self._renew_thread and self._renew_thread.is_alive():
            return
        interval = interval_seconds if interval_seconds is not None else max(0.2, min(self.ttl_seconds / 3.0, 20.0))
        stop_evt = threading.Event()
        self._renew_stop_event = stop_evt

        def _renew_loop():
            while not stop_evt.wait(timeout=interval):
                if not self.acquired:
                    break
                if not self.extend():
                    logger.warning(
                        "Turn lock lease renewal failed or ownership lost for interview %s.",
                        self.interview_id,
                    )
                    break

        t = threading.Thread(
            target=_renew_loop,
            name=f"turn-lock-renew-{self.interview_id[:8]}",
            daemon=True,
        )
        self._renew_thread = t
        t.start()

    def stop_renewal(self) -> None:
        if self._renew_stop_event is not None:
            self._renew_stop_event.set()
        if self._renew_thread is not None and self._renew_thread.is_alive():
            self._renew_thread.join(timeout=1.0)
        self._renew_thread = None
        self._renew_stop_event = None

    def release(self) -> bool:
        self.stop_renewal()
        if not self.acquired:
            return False

        released = False
        if self._used_local_fallback:
            local_lock = _get_local_lock(self.interview_id)
            try:
                local_lock.release()
                released = True
            except RuntimeError:
                released = False
            self.acquired = False
            return released

        client = None
        try:
            client = _open_redis()
            res = client.eval(_RELEASE_IF_OWNER_LUA, 1, self.key, self.owner_token)
            released = int(res or 0) == 1
        except Exception as err:
            logger.warning("Failed releasing Redis turn lock for interview %s: %s", self.interview_id, err)
        finally:
            self.acquired = False
            if client is not None:
                try:
                    client.close()
                except Exception:
                    pass
        return released
