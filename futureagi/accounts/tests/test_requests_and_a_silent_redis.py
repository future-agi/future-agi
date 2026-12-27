"""A Redis that takes connections and does not answer does not hold a request."""

import asyncio
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest
import redis
from asgiref.sync import async_to_sync
from django.urls import get_resolver

from accounts.tests.test_key_cache_publish_timeout import SilentRedis
from tfc.utils import request_redis
from tfc.utils.request_redis import RequestRedis

LIMIT = 0.3
# Without a limit the stand-in lets a caller go after 8 seconds.
SOON = 2.0


@pytest.fixture
def silent(settings):
    server = SilentRedis().start()
    settings.REDIS_URL = server.url
    settings.REDIS_CACHE_SOCKET_CONNECT_TIMEOUT_SECONDS = LIMIT
    settings.REDIS_CACHE_SOCKET_TIMEOUT_SECONDS = LIMIT
    yield server
    server.close()


@pytest.fixture
def usage(silent, monkeypatch):
    """The client of the usage limits, as a web process makes it."""
    emitter = pytest.importorskip("ee.usage.services.emitter")
    monkeypatch.setattr(request_redis, "_answers_requests", True)
    monkeypatch.setattr(emitter, "_redis_client", None)
    return emitter


def _seconds(call):
    started = time.monotonic()
    result = call()
    return result, time.monotonic() - started


def test_a_command_gives_up_and_the_next_ones_do_not_wait(silent):
    client = RequestRedis.at(f"{silent.url}?socket_timeout=30")

    def ask():
        with pytest.raises(redis.TimeoutError):
            client.incr("counter")

    for _ in range(2):
        assert LIMIT <= _seconds(ask)[1] < SOON
    assert _seconds(lambda: [ask() for _ in range(20)])[1] < LIMIT
    client._silent_until = 0.0  # the moment has passed: it asks again, once
    assert _seconds(ask)[1] >= LIMIT
    assert _seconds(lambda: [ask() for _ in range(20)])[1] < LIMIT


def test_many_who_ask_in_one_silent_moment_do_not_stop_the_next(silent, monkeypatch):
    client = RequestRedis.at(silent.url)

    def ask(_number):
        with pytest.raises(redis.TimeoutError):
            client.get("key")

    with ThreadPoolExecutor(5) as together:
        list(together.map(ask, range(5)))
    monkeypatch.setattr(redis.Redis, "execute_command", lambda *_a, **_o: "back")
    assert client.get("key") == "back"


def test_one_slow_answer_does_not_stop_the_next_commands(silent, monkeypatch):
    client = RequestRedis.at(silent.url)
    answers = iter(["slow", "one", "slow", "two", "slow", "slow"])

    def answer(*_args, **_options):
        said = next(answers)
        if said == "slow":
            raise redis.TimeoutError("slow")
        return said

    monkeypatch.setattr(redis.Redis, "execute_command", answer)
    heard = []
    for _ in range(7):
        try:
            heard.append(client.get("key"))
        except redis.TimeoutError as error:
            heard.append(str(error))
    assert heard == [
        *["slow", "one", "slow", "two", "slow", "slow"],
        "Redis gave no answer a moment ago",
    ]


def test_a_broken_connection_is_made_once_more_and_a_silent_one_is_not(silent):
    retry = RequestRedis.at(silent.url).connection_pool.connection_kwargs["retry"]
    for error, tries in ((redis.ConnectionError, 2), (redis.TimeoutError, 1)):
        asked = []

        def ask(asked=asked, error=error):
            asked.append(1)
            raise error("no")

        with pytest.raises(error):
            retry.call_with_retry(ask, lambda _: None)
        assert len(asked) == tries


def test_a_command_that_says_how_long_it_waits_is_not_cut_short(silent, monkeypatch):
    client = RequestRedis.at(silent.url)
    asked = []
    monkeypatch.setattr(
        client._patient, "execute_command", lambda *args, **_: asked.append(args)
    )
    client.xreadgroup("workers", "one", {"usage:events": ">"}, block=2000)
    assert asked[0][0] == "XREADGROUP"
    limits = client._patient.connection_pool.connection_kwargs
    assert limits.get("socket_timeout") is None


def test_only_a_web_process_limits_the_wait(usage, monkeypatch):
    assert isinstance(usage.get_redis(), RequestRedis)
    monkeypatch.setattr(usage, "_redis_client", None)
    monkeypatch.setattr(request_redis, "_answers_requests", False)
    assert not isinstance(usage.get_redis(), RequestRedis)


@pytest.mark.django_db
def test_a_signed_in_request_is_answered(signed_in_client, silent, usage):
    # The first request of a process loads the views, which is not timed here.
    assert get_resolver().url_patterns
    response, seconds = _seconds(lambda: signed_in_client.get("/accounts/user-info/"))
    assert response.status_code == 200
    assert silent._conns, "the request did not ask the silent Redis"
    assert seconds < 2 * SOON


def test_the_live_updates_give_up_and_a_reader_waits(silent):
    from tfc.channel_layers import TimeLimitedRedisChannelLayer

    layer = TimeLimitedRedisChannelLayer(hosts=[silent.url])

    def send():
        with pytest.raises(redis.TimeoutError):
            async_to_sync(layer.group_send)("group", {"type": "changed"})

    assert _seconds(send)[1] < SOON

    async def read():
        channel = await layer.new_channel()
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(layer.receive(channel), SOON)

    async_to_sync(read)()


@pytest.mark.parametrize("known", [True, False], ids=["with-an-id", "without-an-id"])
def test_a_use_that_redis_does_not_take_is_kept_or_reported(
    usage, settings, monkeypatch, known
):
    """The request goes on. What can be counted once however often it is sent waits
    for Redis; the rest raises the alarm for lost usage."""
    settings.USAGE_EVENTS_ENABLED = True
    monkeypatch.setattr(usage, "STREAM_TIMEOUT_SECONDS", LIMIT)
    monkeypatch.setattr(usage, "_consumer_started", True)
    unsent = usage.UnsentUsage(first_wait=30, longest_wait=30)
    monkeypatch.setattr(usage, "_unsent", unsent)
    alarms = []
    monkeypatch.setattr(
        usage, "capture_message", lambda name, **said: alarms.append((name, said))
    )
    usage._get_stream_redis.cache_clear()
    event = usage.UsageEvent(
        org_id="one",
        event_type="gateway_request",
        amount=1,
        **({"event_id": str(uuid.uuid4())} if known else {}),
    )
    try:
        assert _seconds(lambda: usage.emit(event))[1] < SOON
        assert len(unsent._waiting) == known
        [(name, said)] = alarms
        assert name == "usage_event_emit_failed"
        assert said["context"]["billing"] == {
            "org_id": "one",
            "amount": 1,
            "kept": known,
        }
    finally:
        usage._get_stream_redis.cache_clear()
        unsent.forget()
