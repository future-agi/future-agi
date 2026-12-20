"""Redis client spans are named by command and record only the shape of the key."""

import asyncio
import uuid

import pytest
import redis
import redis.asyncio
from django.conf import settings
from opentelemetry import trace
from opentelemetry.instrumentation.redis import RedisInstrumentor
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from tfc.telemetry import instrumentation

pytestmark = pytest.mark.integration

ORG = "6f1c2a9e-4b7d-4e21-9a3c-0d5e8f7b1a24"  # synthetic
# Every form of the id that must stay out of span names and attributes,
# including the first and last groups a truncated key would keep.
ID_FORMS = (ORG, uuid.UUID(ORG).hex, ORG.split("-")[0], ORG.split("-")[-1])


@pytest.fixture
def exporter(monkeypatch):
    """Apply instrument_redis() with its hooks, exporting to memory."""
    instrumentor = RedisInstrumentor()
    was_instrumented = instrumentor.is_instrumented_by_opentelemetry
    if was_instrumented:
        instrumentor.uninstrument()
    real_provider = trace.get_tracer_provider()
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(trace, "get_tracer_provider", lambda: provider)
    assert instrumentation.instrument_redis()
    yield exporter
    instrumentor.uninstrument()
    if was_instrumented:
        instrumentor.instrument(
            tracer_provider=real_provider,
            request_hook=instrumentation._redis_request_hook,
            response_hook=instrumentation._redis_response_hook,
        )


@pytest.fixture
def client(exporter):
    client = redis.Redis.from_url(settings.REDIS_URL)
    yield client
    client.close()


def _only_span(exporter):
    spans = exporter.get_finished_spans()
    assert len(spans) == 1, [span.name for span in spans]
    return spans[0]


def _assert_no_id(span):
    seen = repr(
        (
            span.name,
            dict(span.attributes),
            [(event.name, dict(event.attributes)) for event in span.events],
        )
    )
    assert not [form for form in ID_FORMS if form in seen], seen


@pytest.mark.parametrize(
    "key,pattern",
    [
        (f"budget:{ORG}:tokens", "budget:{id}:tokens"),
        (f"budget:{uuid.UUID(ORG).hex}:tokens", "budget:{id}:tokens"),
        (f"usage:{ORG}:ai_credits:2026-11", "usage:{id}:ai_credits:{id}"),
        # The django-redis form: KEY_PREFIX and version come first.
        (f"futureagi:1:budget:{ORG}:tokens", "futureagi:{id}:budget:{id}:*"),
        # The id straddles the 50th character.
        (
            f"tenant_cache_entries_for_budgets:{ORG}:tokens",
            "tenant_cache_entries_for_budgets:{id}:tokens",
        ),
        (f"budget:{ORG}:tokens".encode(), "budget:{id}:tokens"),
    ],
    ids=["uuid", "hex-uuid", "dated", "django-prefix", "long", "bytes"],
)
def test_get_span_is_named_by_command(exporter, client, key, pattern):
    client.get(key)

    span = _only_span(exporter)
    assert span.name == "GET"
    assert span.attributes["db.redis.key_pattern"] == pattern
    assert span.attributes["db.statement"] == "GET ?"
    _assert_no_id(span)


def test_set_and_mget_spans_are_named_by_command(exporter, client):
    first, second = f"budget:{ORG}:tokens", f"budget:{ORG}:requests"
    client.set(first, "1", ex=60)
    span = _only_span(exporter)
    assert span.name == "SET"
    assert span.attributes["db.redis.key_pattern"] == "budget:{id}:tokens"
    _assert_no_id(span)
    exporter.clear()

    assert client.mget([first, second]) == [b"1", None]

    span = _only_span(exporter)
    assert span.name == "MGET"
    assert span.attributes["db.redis.key_pattern"] == "budget:{id}:tokens"
    _assert_no_id(span)


def test_hash_field_is_recorded_as_a_pattern(exporter, client):
    key = f"limits:{ORG}"
    client.hset(key, ORG, 5)
    client.expire(key, 60)
    exporter.clear()

    assert client.hget(key, ORG) == b"5"

    span = _only_span(exporter)
    assert span.name == "HGET"
    assert span.attributes["db.redis.key_pattern"] == "limits:{id}"
    assert span.attributes["db.redis.field_pattern"] == "{id}"
    _assert_no_id(span)


@pytest.mark.parametrize("rounds", [1, 3])
def test_pipeline_name_does_not_grow_with_its_length(exporter, client, rounds):
    with client.pipeline() as pipe:
        for _ in range(rounds):
            pipe.set(f"budget:{ORG}:tokens", "1", ex=60)
            pipe.get(f"budget:{ORG}:tokens")
        pipe.execute()

    span = _only_span(exporter)
    assert span.name == "PIPELINE GET SET"
    assert span.attributes["db.redis.pipeline_length"] == 2 * rounds
    _assert_no_id(span)


def test_watched_pipeline_commands_keep_their_names(exporter, client):
    key = f"budget:{ORG}:tokens"
    with client.pipeline() as pipe:
        pipe.watch(key)
        pipe.get(key)

    spans = exporter.get_finished_spans()
    assert [span.name for span in spans] == ["WATCH", "GET"]
    for span in spans:
        assert span.attributes["db.redis.key_pattern"] == "budget:{id}:tokens"
        _assert_no_id(span)


def test_async_client_span_is_named_by_command(exporter):
    async def read():
        client = redis.asyncio.Redis.from_url(settings.REDIS_URL)
        try:
            await client.get(f"budget:{ORG}:tokens")
        finally:
            await client.aclose()

    asyncio.run(read())

    span = _only_span(exporter)
    assert span.name == "GET"
    assert span.attributes["db.redis.key_pattern"] == "budget:{id}:tokens"
    _assert_no_id(span)
