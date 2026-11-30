"""Redis keys recorded by the SDK's own Redis instrumentation stay off the wire.

The SDK's Redis integration is enabled automatically by ``init_sentry``. It
names each span after the command and its first argument, and tags the span
with that key, so in process a span reads ``GET 'budget:<id>:tokens'``. Keys
here embed organization ids, so the send hooks must rebuild those spans from
structural fields before the transaction or any error event leaves the process.
"""

import asyncio
import copy
import json
import os
import uuid

import pytest
import redis
import redis.asyncio as aioredis
import sentry_sdk
from django.core.cache import caches
from django.test import override_settings

from tfc.logging import sentry
from tfc.tests.sentry_capture import MemoryWire

REDIS_URL = os.environ.get("REDIS_URL", "redis://localhost:16379/0")


def _forms(org: uuid.UUID) -> list[str]:
    text = str(org)
    return [text, text.upper(), org.hex, org.hex.upper()]


def _exercise_redis(org: uuid.UUID) -> list[str]:
    """Run the key shapes the application uses; return every key written."""
    budget = f"budget:{org}:tokens"
    usage = f"usage:{org.hex}:calls"
    limits = f"budget:{org}:limits"
    client = redis.Redis.from_url(REDIS_URL)
    client.set(budget, str(org), ex=60)
    client.get(budget)
    client.ttl(budget)
    client.incr(usage)
    client.expire(usage, 60)
    client.mget(budget, usage)
    client.hset(limits, str(org), 1)
    client.hget(limits, str(org))
    with client.pipeline(transaction=False) as pipe:
        pipe.get(budget).incr(usage).execute()
    with client.pipeline(transaction=True) as pipe:
        pipe.get(budget).ttl(usage).execute()
    client.delete(limits)

    async def async_calls() -> None:
        async_client = aioredis.from_url(REDIS_URL)
        try:
            await async_client.get(budget)
            await async_client.set(f"usage:{org}:session", 1, ex=60)
        finally:
            await async_client.aclose()

    asyncio.run(async_calls())

    # django-redis adds its own prefix and version: "futureagi:1:budget:<id>:...".
    django_redis = {
        "default": {
            "BACKEND": "django_redis.cache.RedisCache",
            "LOCATION": REDIS_URL,
            "OPTIONS": {"CLIENT_CLASS": "django_redis.client.DefaultClient"},
            "KEY_PREFIX": "futureagi",
            "TIMEOUT": 60,
        }
    }
    with override_settings(CACHES=django_redis):
        cache = caches["default"]
        cache.set(f"budget:{org}:cached", 1)
        cache.get(f"budget:{org}:cached")
        cache.get_many([f"usage:{org}:a", f"usage:{org.hex}:b"])
        cache.delete(f"budget:{org}:cached")

    return [budget, usage, limits, f"usage:{org}:session"]


@pytest.mark.parametrize("component", ["django", "celery", "temporal"])
def test_redis_keys_never_reach_the_wire(monkeypatch, component):
    org = uuid.uuid4()
    wire = MemoryWire()
    before_transaction: list[dict] = []
    before_error: list[dict] = []
    global_scope = sentry_sdk.get_global_scope()
    previous = global_scope.client
    original_init = sentry_sdk.init
    original_transaction_hook = sentry._before_send_transaction
    original_error_hook = sentry._get_before_send

    def use_memory(**options):
        return original_init(transport=wire, **options)

    def record_transaction(event, hint):
        before_transaction.append(copy.deepcopy(event))
        return original_transaction_hook(event, hint)

    def record_error_hook():
        hook = original_error_hook()

        def record_error(event, hint):
            before_error.append(copy.deepcopy(event))
            return hook(event, hint)

        return record_error

    monkeypatch.setattr(sentry_sdk, "init", use_memory)
    monkeypatch.setattr(sentry, "_before_send_transaction", record_transaction)
    monkeypatch.setattr(sentry, "_get_before_send", record_error_hook)
    monkeypatch.setattr(sentry, "SENTRY_ENABLED", True)
    monkeypatch.setattr(
        sentry,
        "SENTRY_DSN",
        "https://aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa@localhost.invalid/1",
    )
    monkeypatch.setattr(sentry, "IS_STAGING", False)
    monkeypatch.setattr(sentry, "TRACES_SAMPLE_RATE", 1.0)
    monkeypatch.setattr(sentry, "PROFILES_SAMPLE_RATE", 0.0)
    monkeypatch.setattr(sentry, "_initialized_components", set())
    keys: list[str] = []
    try:
        with sentry_sdk.isolation_scope() as scope:
            scope.clear_breadcrumbs()
            assert sentry.init_sentry(component=component)
            client = sentry_sdk.get_client()
            assert client.transport is wire
            assert client.get_integration("redis") is not None
            with sentry_sdk.start_transaction(name="redis key check", op="qa.root"):
                keys = _exercise_redis(org)
                # A failing command leaves its span open and current, so the
                # error event's trace context is that span.
                try:
                    redis.Redis.from_url(REDIS_URL).execute_command(
                        "NOSUCHCOMMAND", f"budget:{org}:missing"
                    )
                except redis.ResponseError as exc:
                    sentry_sdk.capture_exception(exc)
                else:
                    pytest.fail("the unknown command should fail")
    finally:
        try:
            if global_scope.client is not previous:
                global_scope.client.flush()
                global_scope.client.close()
        finally:
            global_scope.set_client(previous)
            if keys:
                redis.Redis.from_url(REDIS_URL).delete(*keys)

    # The SDK really recorded the raw keys, so a clean wire is not vacuous.
    [pre_txn] = before_transaction
    pre_redis = [s for s in pre_txn["spans"] if s.get("op") == "db.redis"]
    assert len(pre_redis) >= 12
    assert any(str(org) in (s.get("description") or "") for s in pre_redis)
    assert any(
        str(org) in json.dumps(s.get("tags"), default=str) for s in pre_redis
    ), "the SDK tags single-key commands with the key"
    assert any(
        str(org) in json.dumps(s.get("data"), default=str) for s in pre_redis
    ), "the SDK records pipeline commands with their keys"
    if component == "django":
        assert any(
            s.get("op") == "cache.get" and str(org) in (s.get("description") or "")
            for s in pre_txn["spans"]
        ), "Django cache spans are named after the key"
    [pre_error] = before_error
    assert str(org) in json.dumps(pre_error["contexts"]["trace"], default=str)

    # Nothing of the id leaves the process, in any envelope item.
    sent = b"".join(wire.raw).decode("utf-8", "replace")
    for form in _forms(org):
        assert form not in sent

    [txn] = [body for _, kind, body in wire.items if kind == "transaction"]
    [error] = [body for _, kind, body in wire.items if kind == "event"]
    redis_spans = [s for s in txn["spans"] if s.get("op") == "db.redis"]
    # Every redis span still arrives, linked into the trace, with no text
    # beyond its structure: no description, no key tag, no command data.
    assert len(redis_spans) == len(pre_redis)
    for span in redis_spans:
        assert span["origin"] == "auto.db.redis"
        assert span["trace_id"] == txn["contexts"]["trace"]["trace_id"]
        assert "description" not in span
        assert set(span.get("tags", {})) <= {"status"}
        assert set(span.get("data", {})) <= {"exception.type"}
    assert "description" not in error["contexts"]["trace"]
    for crumb in error.get("breadcrumbs", {}).get("values", []):
        for form in _forms(org):
            assert form not in json.dumps(crumb, default=str)
