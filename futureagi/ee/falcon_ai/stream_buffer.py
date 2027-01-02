import json
import os
import time

import redis
import structlog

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
# The name that the page gave to the turn these keys are about. Longer than any run.
TURN_PREFIX = "falcon:turn:"
TURN_TTL = 24 * 60 * 60
ANY_TURN = "1"
ALIVE_PREFIX = "falcon:alive:"
# A run that gives signs of life does so every BEAT_SECONDS. After SILENT_SECONDS
# without one its worker is dead: "running" would stay for the whole STREAM_TTL.
BEAT_SECONDS = 10
SILENT_SECONDS = 45
RUN_PREFIX = "falcon:run:"
# A run that has a yes in its hands says so again and again. Silent for longer, its
# worker is gone.
RUN_SIGN_SECONDS = 45


class StreamBuffer:
    """Buffers agent streaming events in Redis for reconnection support.

    Events are stored in a Redis list so that when a user disconnects and
    reconnects, the frontend can request a replay of all events that were
    emitted while the socket was down.
    """

    _pool = None

    @classmethod
    def _get_redis(cls):
        if cls._pool is None:
            cls._pool = redis.ConnectionPool.from_url(REDIS_URL, decode_responses=True)
        return redis.Redis(connection_pool=cls._pool)

    def __init__(self, conversation_id):
        self.conversation_id = str(conversation_id)
        self.stream_key = f"{STREAM_PREFIX}{self.conversation_id}"
        self.status_key = f"{STATUS_PREFIX}{self.conversation_id}"
        self.stop_key = f"{STOP_PREFIX}{self.conversation_id}"
        self.alive_key = f"{ALIVE_PREFIX}{self.conversation_id}"
        self.turn_key = f"{TURN_PREFIX}{self.conversation_id}"
        self._redis = self._get_redis()
        # Events that Redis did not take. They go in before the next one. The first may
        # be there: the connection can break between the write and the answer.
        self._unwritten: list[str] = []
        self._may_be_written = False

    def name_turn(self, turn_id: str):
        """Keep the name of the turn that begins now."""
        try:
            self._redis.set(self.turn_key, turn_id, ex=TURN_TTL)
        except redis.RedisError as e:
            logger.warning("stream_buffer_name_turn_failed", error=str(e))

    def turn_id(self) -> str | None:
        """The name of the running or last turn, None when it is not known. Its last
        event says it. The key is for a run without one: an older worker, which does
        not know the key, begins its run and leaves it as it was."""
        try:
            if last := self._last_event():
                name: str | None = (json.loads(last).get("data") or {}).get("turn_id")
            else:
                name = self._redis.get(self.turn_key)
            return name
        except Exception as e:  # noqa: BLE001 - not known is an answer, too
            logger.warning("stream_buffer_turn_id_failed", error=str(e))
            return None

    def _last_event(self) -> str | None:
        last = self._redis.lrange(self.stream_key, -1, -1)
        return last[0] if last else None

    def request_stop(self, turn_id: str | None = None, *, is_current: bool = True):
        """Record an explicit cross-worker stop request for this conversation, and for
        which turn. One with a name has a key of its own: another turn of the chat may
        begin, or be stopped, before it is read."""
        try:
            if turn_id:
                self._redis.set(f"{self.stop_key}:{turn_id}", "1", ex=STREAM_TTL)
            if is_current:
                # Older workers know only this one, and take it whatever it says.
                self._redis.set(self.stop_key, turn_id or ANY_TURN, ex=STREAM_TTL)
        except redis.RedisError as e:
            logger.warning("stream_buffer_request_stop_failed", error=str(e))

    def is_stop_requested(self, turn_id: str | None = None) -> bool:
        """Return whether an explicit stop request is pending for this turn."""
        try:
            asked = self._redis.get(self.stop_key)
            if asked and asked in (ANY_TURN, turn_id):
                return True
            return bool(turn_id and self._redis.get(f"{self.stop_key}:{turn_id}"))
        except redis.RedisError as e:
            logger.warning("stream_buffer_is_stop_requested_failed", error=str(e))
            return False

    def clear_stop(self):
        """Clear any prior stop flag before starting a new run."""
        try:
            self._redis.delete(self.stop_key)
        except redis.RedisError as e:
            logger.warning("stream_buffer_clear_stop_failed", error=str(e))

    def show_life(self, run: str):
        """A sign of life of one run, for those who ask what became of its changes."""
        try:
            self._redis.set(self._run_key(run), "1", ex=RUN_SIGN_SECONDS)
        except redis.RedisError as e:
            logger.warning("stream_buffer_show_life_failed", error=str(e))

    def run_lives(self, run: str) -> bool:
        try:
            return bool(self._redis.get(self._run_key(run)))
        except redis.RedisError as e:
            logger.warning("stream_buffer_run_lives_failed", error=str(e))
            return False

    def _run_key(self, run: str) -> str:
        return f"{RUN_PREFIX}{self.conversation_id}:{run}"

    def set_status(self, status):
        """Set conversation agent status: 'running', 'done', 'error', 'cancelled'.
        The last one is tried again: a chat that goes on reading as running locks every
        page that opens it."""
        for tries_left in reversed(range(1 if status == "running" else 3)):
            try:
                self._redis.set(self.status_key, status, ex=STREAM_TTL)
                return
            except Exception as e:
                logger.warning("stream_buffer_set_status_failed", error=str(e))
                if tries_left:
                    time.sleep(0.2)

    def beat(self):
        """Give a sign of life of the run that works on this conversation."""
        try:
            self._redis.set(self.alive_key, "1", ex=STREAM_TTL)
        except Exception as e:  # noqa: BLE001 - a turn goes on without its live state
            logger.warning("stream_buffer_beat_failed", error=str(e))

    def end_beats(self):
        """The run is over. What comes next may be one that gives no signs of life."""
        try:
            self._redis.delete(self.alive_key)
        except Exception as e:  # noqa: BLE001 - a turn goes on without its live state
            logger.warning("stream_buffer_end_beats_failed", error=str(e))

    def has_fallen_silent(self) -> bool:
        """Whether the worker of a running turn is dead: it gave signs of life and no
        longer does. A run that never gave one, of older code, is left alone."""
        try:
            if self._redis.get(self.status_key) != "running":
                return False
            # The age of the last sign, by the clock of Redis alone.
            left = self._redis.ttl(self.alive_key)
        except Exception as e:  # noqa: BLE001 - a turn goes on without its live state
            logger.warning("stream_buffer_silence_check_failed", error=str(e))
            return False
        return isinstance(left, int) and 0 <= left < STREAM_TTL - SILENT_SECONDS

    def get_status(self):
        """Get current agent status for this conversation. A turn whose worker died
        reads as cancelled: nobody works on it any more."""
        try:
            status = self._redis.get(self.status_key)
        except Exception as e:
            logger.warning("stream_buffer_get_status_failed", error=str(e))
            return None
        if status == "running" and self.has_fallen_silent():
            return "cancelled"
        return status

    def append_event(self, event_data) -> int:
        """Append an event, which has its number in ``seq``. Returns how many there are,
        0 when Redis did not take it: then it goes in with the next one."""
        try:
            self._unwritten.append(json.dumps(event_data))
            raw_seq = self._write()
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

    def _write(self):
        raw_seq = None
        if (
            self._may_be_written
            and self._unwritten
            and self._last_event() == self._unwritten[0]
        ):
            self._unwritten.pop(0)
        self._may_be_written = True
        while self._unwritten:
            raw_seq = self._redis.rpush(self.stream_key, self._unwritten[0])
            self._unwritten.pop(0)
        self._may_be_written = False
        return raw_seq

    def get_events_after(self, last_seq: int = 0) -> list[dict]:
        """The buffered events with a number above ``last_seq``. The place in the list is
        not the number: an event that was never written leaves no gap in the list."""
        after = max(0, int(last_seq or 0))
        try:
            events = []
            raw_events = self._redis.lrange(self.stream_key, 0, -1)
            for place, raw in enumerate(raw_events, start=1):
                parsed = json.loads(raw)
                if isinstance(parsed, dict) and parsed.setdefault("seq", place) > after:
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
            self._redis.delete(self.turn_key)
            # A dead worker leaves its last sign of life behind.
            self._redis.delete(self.alive_key)
        except Exception as e:
            logger.warning("stream_buffer_clear_failed", error=str(e))

    def cleanup_after_done(self):
        """Mark the stream as done and set TTL so both keys expire."""
        try:
            self._write()
            self._redis.expire(self.stream_key, STREAM_TTL)
        except Exception as e:
            logger.warning("stream_buffer_cleanup_failed", error=str(e))
        self.set_status("done")
