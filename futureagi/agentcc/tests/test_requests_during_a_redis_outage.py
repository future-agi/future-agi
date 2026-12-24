"""Gateway requests reported while Redis is away are counted, and counted once.

The gateway sends a batch again when the answer comes late, and an outage makes
the answer late. With log storage off only the cache in Redis tells that a request
comes again.
"""

import time
from unittest.mock import patch

import pytest
import redis

from accounts.models import Organization
from agentcc.models import AgentccAPIKey
from agentcc.services import request_metrics
from agentcc.services.log_ingestion import ingest_request_logs
from agentcc.tests.test_gateway_log_storage_mode import _entry, _set_mode
from ee.usage.services import emitter
from ee.usage.services.unsent_usage import UnsentUsage

pytestmark = pytest.mark.django_db


class FakeRedis:
    """The usage stream and the cache, each away while its error is set."""

    def __init__(self):
        self.stream, self.values = [], {}
        self.stream_error = self.cache_error = None
        self.asked = 0

    def xadd(self, key, fields, maxlen=None):
        if self.stream_error is not None:
            raise self.stream_error
        self.stream.append(fields)

    def add(self, key, value, timeout=None):
        self.asked += 1
        if self.cache_error is not None:
            raise self.cache_error
        if key in self.values:
            return False
        self.values[key] = value
        return True

    def get(self, key):
        return self.values.get(key)

    def go_away(self):
        self.stream_error = self.cache_error = redis.ConnectionError("refused")

    def come_back(self):
        self.stream_error = self.cache_error = None

    def counted(self, org, event_type="gateway_request"):
        """What the counting job makes of the stream: one event for each event_id."""
        events = {
            fields["event_id"]: float(fields["amount"])
            for fields in self.stream
            if fields["org_id"] == str(org.id) and fields["event_type"] == event_type
        }
        return sum(events.values())


@pytest.fixture
def server(monkeypatch, settings):
    settings.USAGE_EVENTS_ENABLED = True
    fake = FakeRedis()
    monkeypatch.setattr(request_metrics, "cache", fake)
    monkeypatch.setattr(emitter, "get_redis", lambda: fake)
    monkeypatch.setattr(emitter, "_get_resend_redis", lambda: fake)
    monkeypatch.setattr(emitter, "_consumer_started", True)
    unsent = UnsentUsage(first_wait=0.01, longest_wait=0.02)
    monkeypatch.setattr(emitter, "_unsent", unsent)
    with patch("ee.usage.deployment.DeploymentMode.is_oss", return_value=False):
        yield fake
    unsent.close()


@pytest.fixture
def org(organization):
    _set_mode(organization, "off")
    return organization


def _batch(org, count, name="call", **fields):
    return [_entry(org, f"{name}-{org.id}-{n}", **fields) for n in range(count)]


def _all_sent(seconds=5.0):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if not emitter._unsent._waiting and emitter._unsent._thread is None:
            return True
        time.sleep(0.01)
    return False


@pytest.mark.parametrize("after", [0, 1], ids=["only-during", "also-after"])
def test_a_batch_that_comes_again_is_counted_once(server, org, after):
    other = Organization.objects.create(name="Second company")
    _set_mode(other, "off")
    batch = [*_batch(org, 20), *_batch(other, 8)]

    server.go_away()
    for _ in range(4):
        ingest_request_logs(batch)
    assert server.stream == []
    server.come_back()
    for _ in range(after):
        ingest_request_logs(batch)

    assert _all_sent()
    assert (server.counted(org), server.counted(other)) == (20, 8)


def test_requests_counted_before_the_outage_are_not_counted_again(server, org):
    batch = _batch(org, 5)
    ingest_request_logs(batch)
    server.go_away()
    # Sent again together with new ones.
    ingest_request_logs([*batch, *_batch(org, 3, "new")])
    server.come_back()

    assert _all_sent()
    assert server.counted(org) == 8


def test_an_outage_between_the_check_and_the_report(server, org):
    server.stream_error = redis.ConnectionError("refused")
    ingest_request_logs(_batch(org, 5))
    server.come_back()
    ingest_request_logs(_batch(org, 5))

    assert _all_sent()
    assert server.counted(org) == 5


def test_a_check_whose_answer_was_lost(server, org):
    add = server.add

    def add_and_lose_the_answer(key, value, timeout=None):
        add(key, value, timeout)
        raise redis.TimeoutError("no answer")

    with patch.object(server, "add", add_and_lose_the_answer):
        ingest_request_logs(_batch(org, 5))

    assert _all_sent()
    assert server.counted(org) == 5


def test_a_silent_cache_is_asked_once_for_a_batch(server, org):
    """Each question waits for its time limit, and the gateway gives up."""
    server.stream_error = server.cache_error = redis.TimeoutError("no answer")
    with patch.object(emitter._unsent, "keep", return_value=True):
        ingest_request_logs(_batch(org, 50))

    assert server.asked == 1


def test_usage_that_cannot_be_told_yet_does_not_hold_up_the_rest(server, org):
    server.go_away()
    ingest_request_logs(_batch(org, 5))
    other = Organization.objects.create(name="Second company")
    _set_mode(other, "raw_050")
    ingest_request_logs(_batch(other, 2))
    server.stream_error = None

    end = time.monotonic() + 5
    while server.counted(other) != 2 and time.monotonic() < end:
        time.sleep(0.01)
    assert (server.counted(org), server.counted(other)) == (0, 2)

    server.come_back()
    assert _all_sent()
    assert server.counted(org) == 5


def test_what_the_requests_count_as_is_not_forgotten(server, org):
    server.go_away()
    ingest_request_logs(
        [
            *_batch(org, 2),
            *_batch(
                org,
                3,
                "semantic",
                cache_hit=True,
                metadata={"cache_status": "hit_semantic"},
            ),
            *_batch(
                org, 4, "refused", error_code="usage_paused", error_source="gateway"
            ),
        ]
    )
    server.come_back()

    assert _all_sent()
    assert server.counted(org) == 2
    assert server.counted(org, "gateway_cache_hit") == 3


def test_requests_of_the_platform_stay_free(server, org):
    server.go_away()
    ingest_request_logs(
        _batch(org, 2, metadata={"key_billing": "platform_funded"})
        + _batch(org, 1, "own")
    )
    server.come_back()

    assert _all_sent()
    assert server.counted(org) == 1


def test_with_log_storage_the_database_tells_what_comes_again(server, organization):
    AgentccAPIKey.objects.create(
        gateway_key_id="key-storage-mode", name="key", organization=organization
    )
    _set_mode(organization, "raw_050")
    server.go_away()
    for _ in range(3):
        ingest_request_logs(_batch(organization, 5))
    server.come_back()

    assert _all_sent()
    assert server.counted(organization) == 5
    sizes = [f for f in server.stream if f["event_type"] == "gateway_log_bytes"]
    assert len({fields["event_id"] for fields in sizes}) == 1


def test_a_request_without_an_id_is_not_kept(server, org):
    """Nothing tells that it comes again."""
    server.go_away()
    for _ in range(3):
        ingest_request_logs([_entry(org, "")])
    server.come_back()

    assert _all_sent()
    assert server.counted(org) == 0

    ingest_request_logs([_entry(org, "")])
    assert server.counted(org) == 1
