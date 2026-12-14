"""StreamBuffer status lifetime against a fake Redis with a controllable clock."""

import pytest

from ee.falcon_ai.stream_buffer import STREAM_TTL, StreamBuffer


class FakeRedis:
    def __init__(self):
        self.now = 0.0
        self.values = {}
        self.expiry = {}

    def _purge(self, key):
        deadline = self.expiry.get(key)
        if deadline is not None and self.now >= deadline:
            self.values.pop(key, None)
            self.expiry.pop(key, None)

    def set(self, key, value, ex=None):
        self.values[key] = value
        if ex is None:
            self.expiry.pop(key, None)
        else:
            self.expiry[key] = self.now + ex

    def get(self, key):
        self._purge(key)
        return self.values.get(key)

    def rpush(self, key, value):
        self._purge(key)
        self.values.setdefault(key, []).append(value)

    def expire(self, key, seconds):
        self._purge(key)
        if key not in self.values:
            return False
        self.expiry[key] = self.now + seconds
        return True


@pytest.fixture
def fake_redis(monkeypatch):
    fake = FakeRedis()
    monkeypatch.setattr(StreamBuffer, "_get_redis", classmethod(lambda cls: fake))
    return fake


def test_running_status_survives_events_past_the_ttl(fake_redis):
    buffer = StreamBuffer("conv-1")
    buffer.set_status("running")

    for _ in range(31):
        fake_redis.now += 10
        buffer.append_event({"type": "delta"})

    assert fake_redis.now > STREAM_TTL
    assert buffer.get_status() == "running"


def test_done_status_expires_from_completion(fake_redis):
    buffer = StreamBuffer("conv-2")
    buffer.set_status("running")
    for _ in range(31):
        fake_redis.now += 10
        buffer.append_event({"type": "delta"})

    buffer.cleanup_after_done()
    fake_redis.now += STREAM_TTL - 1
    assert buffer.get_status() == "done"
    fake_redis.now += 1
    assert buffer.get_status() is None


@pytest.mark.parametrize("status", ["done", "cancelled", "error"])
def test_append_event_does_not_extend_terminal_status(fake_redis, status):
    buffer = StreamBuffer("conv-3")
    buffer.set_status(status)

    fake_redis.now += STREAM_TTL - 1
    buffer.append_event({"type": "delta"})
    assert buffer.get_status() == status

    fake_redis.now += 1
    assert buffer.get_status() is None
