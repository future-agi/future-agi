from collections.abc import Callable

import pytest
from redis.exceptions import RedisError

from tfc.utils import payload_storage as payload_storage_module
from tfc.utils.payload_storage import PayloadStorage


class FakeRedis:
    def __init__(self, ping_error: RedisError | None):
        self._ping_error = ping_error
        self._values: dict[str, bytes] = {}

    def ping(self) -> bool:
        if self._ping_error is not None:
            raise self._ping_error
        return True

    def setex(self, key: str, ttl: int, value: bytes) -> None:
        del ttl
        self._values[key] = value

    def get(self, key: str) -> bytes | None:
        return self._values.get(key)

    def getdel(self, key: str) -> bytes | None:
        return self._values.pop(key, None)


def _patch_redis(monkeypatch, ping_errors: list[RedisError | None]):
    clients: list[FakeRedis] = []

    def from_url(*args, **kwargs) -> FakeRedis:
        del args, kwargs
        error = ping_errors.pop(0) if ping_errors else None
        client = FakeRedis(error)
        clients.append(client)
        return client

    monkeypatch.setattr(payload_storage_module.redis, "from_url", from_url)
    return clients


def _patch_clock(monkeypatch) -> Callable[[float], None]:
    current_time = [0.0]
    monkeypatch.setattr(
        payload_storage_module.time, "monotonic", lambda: current_time[0]
    )

    def set_time(value: float) -> None:
        current_time[0] = value

    return set_time


def test_reconnects_after_startup_outage(monkeypatch):
    clients = _patch_redis(monkeypatch, [RedisError("down"), None])
    set_time = _patch_clock(monkeypatch)
    monkeypatch.setattr(payload_storage_module, "_payload_storage", None)
    monkeypatch.setenv("PAYLOAD_STORAGE_REDIS_URL", "redis://test")
    storage = payload_storage_module.get_payload_storage()

    with pytest.raises(RuntimeError, match="Redis is not available"):
        storage.store("payload")

    set_time(5.1)
    key = storage.store("payload")

    assert storage.retrieve(key, delete_after=False) == b"payload"
    assert len(clients) == 2


def test_reconnect_does_not_retry_within_cooldown(monkeypatch):
    clients = _patch_redis(monkeypatch, [RedisError("down"), None])
    set_time = _patch_clock(monkeypatch)
    storage = PayloadStorage(redis_url="redis://test")

    with pytest.raises(RuntimeError, match="Redis is not available"):
        storage.retrieve("payload")

    set_time(4.9)
    with pytest.raises(RuntimeError, match="Redis is not available"):
        storage.store("payload")

    assert len(clients) == 1


def test_still_down_redis_raises_after_retry(monkeypatch):
    clients = _patch_redis(monkeypatch, [RedisError("down"), RedisError("still down")])
    set_time = _patch_clock(monkeypatch)
    storage = PayloadStorage(redis_url="redis://test")
    set_time(5.1)

    with pytest.raises(RuntimeError, match="Redis is not available"):
        storage.store("payload")

    assert len(clients) == 2
