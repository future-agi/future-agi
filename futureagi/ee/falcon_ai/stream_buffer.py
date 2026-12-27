import json
import os

import redis
import structlog

from tfc.utils.request_redis import RequestRedis

logger = structlog.get_logger(__name__)

# Standalone points FALCON_STREAM_REDIS_URL at the evicting cache Redis, so
# replay buffers never fill the gateway's non-evicting store (REDIS_URL).
REDIS_URL = os.environ.get("FALCON_STREAM_REDIS_URL") or os.environ.get(
    "REDIS_URL", "redis://redis:6379/0"
)
STREAM_TTL = 300  # 5 minutes after agent completes
STREAM_PREFIX = "falcon:stream:"
STATUS_PREFIX = "falcon:status:"
STOP_PREFIX = "falcon:stop:"


class StreamBuffer:
    """Buffers agent streaming events in Redis for reconnection support.

    Events are stored in a Redis list so that when a user disconnects and
    reconnects, the frontend can request a replay of all events that were
    emitted while the socket was down.
    """

    _client = None

    @classmethod
    def _get_redis(cls):
        if cls._client is None:
            cls._client = RequestRedis.at(REDIS_URL)
        return cls._client

    def __init__(self, conversation_id):
        self.conversation_id = str(conversation_id)
        self.stream_key = f"{STREAM_PREFIX}{self.conversation_id}"
        self.status_key = f"{STATUS_PREFIX}{self.conversation_id}"
        self.stop_key = f"{STOP_PREFIX}{self.conversation_id}"
        self._redis = self._get_redis()

    def request_stop(self):
        """Record an explicit cross-worker stop request for this conversation."""
        try:
            self._redis.set(self.stop_key, "1", ex=STREAM_TTL)
        except redis.RedisError as e:
            logger.warning("stream_buffer_request_stop_failed", error=str(e))

    def is_stop_requested(self) -> bool:
        """Return whether an explicit stop request is pending for this conversation."""
        try:
            return bool(self._redis.get(self.stop_key))
        except redis.RedisError as e:
            logger.warning("stream_buffer_is_stop_requested_failed", error=str(e))
            return False

    def clear_stop(self):
        """Clear any prior stop flag before starting a new run."""
        try:
            self._redis.delete(self.stop_key)
        except redis.RedisError as e:
            logger.warning("stream_buffer_clear_stop_failed", error=str(e))

    def set_status(self, status):
        """Set conversation agent status: 'running', 'done', 'error', 'cancelled'."""
        try:
            self._redis.set(self.status_key, status, ex=STREAM_TTL)
        except Exception as e:
            logger.warning("stream_buffer_set_status_failed", error=str(e))

    def get_status(self):
        """Get current agent status for this conversation."""
        try:
            return self._redis.get(self.status_key)
        except Exception as e:
            logger.warning("stream_buffer_get_status_failed", error=str(e))
            return None

    def append_event(self, event_data) -> int:
        """Append an event to the stream buffer and return its 1-based sequence."""
        try:
            raw_seq = self._redis.rpush(self.stream_key, json.dumps(event_data))
            seq = int(raw_seq) if raw_seq is not None else 0
            # Refresh TTL on each append to keep the list alive during streaming
            self._redis.expire(self.stream_key, STREAM_TTL)
            # Keep an active turn reading as running; terminal statuses keep
            # their retention measured from when they were set.
            if self._redis.get(self.status_key) == "running":
                self._redis.expire(self.status_key, STREAM_TTL)
            return seq
        except Exception as e:
            logger.warning("stream_buffer_append_failed", error=str(e))
            return 0

    def get_events_after(self, last_seq: int = 0) -> list[dict]:
        """Get buffered events strictly after ``last_seq`` (1-based)."""
        start = max(0, int(last_seq or 0))
        try:
            # By their number, not by their place: where Redis did not keep an
            # event, those after it stand further to the front.
            raw_events = self._redis.lrange(self.stream_key, 0, -1)
            events = []
            for offset, raw in enumerate(raw_events, start=1):
                parsed = json.loads(raw)
                if isinstance(parsed, dict) and "seq" not in parsed:
                    parsed["seq"] = offset
                number = parsed["seq"] if isinstance(parsed, dict) else offset
                if number > start:
                    events.append(parsed)
            return events
        except Exception as e:
            logger.warning("stream_buffer_read_failed", error=str(e))
            return []

    def get_all_events(self):
        """Get all buffered events (for replay on reconnect)."""
        return self.get_events_after(0)

    def clear(self):
        """Clear the stream buffer (events list and stop flag; status set separately)."""
        try:
            self._redis.delete(self.stream_key)
            self._redis.delete(self.stop_key)
        except Exception as e:
            logger.warning("stream_buffer_clear_failed", error=str(e))

    def cleanup_after_done(self):
        """Mark the stream as done and set TTL so both keys expire."""
        try:
            self._redis.expire(self.stream_key, STREAM_TTL)
            self._redis.set(self.status_key, "done", ex=STREAM_TTL)
        except Exception as e:
            logger.warning("stream_buffer_cleanup_failed", error=str(e))
