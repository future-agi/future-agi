"""Unbounded transient payloads stay out of the gateway's Redis.

On Standalone REDIS_URL is the LLM gateway's Redis (budgets, run guards,
revocations, credit outbox), which never evicts: at its cap every write fails
and the gateway refuses calls. Simulate claim-check payloads (no size bound,
up to 6 h) and Falcon replay buffers therefore read their own URL first, which
docker-compose.yml points at the evicting cache Redis, and fall back to
REDIS_URL everywhere else (Distributed, Helm).
"""

from __future__ import annotations

import importlib

import pytest

GATEWAY = "redis://:synthetic@127.0.0.1:6380/4"
CACHE = "redis://:synthetic@127.0.0.1:6379/5"


@pytest.fixture
def payload_storage(monkeypatch):
    module = importlib.import_module("tfc.utils.payload_storage")
    monkeypatch.setattr(module.PayloadStorage, "_connect_redis", lambda self: None)
    return module.PayloadStorage


def test_payloads_use_their_own_redis_when_it_is_set(monkeypatch, payload_storage):
    monkeypatch.setenv("REDIS_URL", GATEWAY)
    monkeypatch.setenv("PAYLOAD_STORAGE_REDIS_URL", CACHE)
    assert payload_storage()._redis_url == CACHE


def test_payloads_fall_back_to_redis_url(monkeypatch, payload_storage):
    monkeypatch.setenv("REDIS_URL", GATEWAY)
    monkeypatch.delenv("PAYLOAD_STORAGE_REDIS_URL", raising=False)
    assert payload_storage()._redis_url == GATEWAY
    assert payload_storage(redis_url=CACHE)._redis_url == CACHE


def test_falcon_replay_buffers_use_their_own_redis_when_it_is_set(monkeypatch):
    module = importlib.import_module("ee.falcon_ai.stream_buffer")
    try:
        monkeypatch.setenv("REDIS_URL", GATEWAY)
        monkeypatch.setenv("FALCON_STREAM_REDIS_URL", CACHE)
        assert importlib.reload(module).REDIS_URL == CACHE
        monkeypatch.delenv("FALCON_STREAM_REDIS_URL")
        assert importlib.reload(module).REDIS_URL == GATEWAY
    finally:
        monkeypatch.undo()
        importlib.reload(module)
