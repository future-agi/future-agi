"""Gateway requests reported while Redis is away are counted, and counted once.

The gateway sends a batch again when the answer comes late, and an outage makes
the answer late. The database tells that a request comes again, also when its log
is not stored: Redis can come back without its data.
"""

import threading
import time
from datetime import timedelta
from unittest.mock import patch
from uuid import uuid4

import pytest
import redis
from django.core.cache import cache
from django.db import OperationalError, connections
from django.utils import timezone

from accounts.models import Organization
from agentcc.models import AgentccAPIKey, AgentccCountedRequest
from agentcc.services import request_metrics
from agentcc.services.log_ingestion import ingest_request_logs
from agentcc.tests.test_gateway_log_storage_mode import _entry, _set_mode
from ee.usage.services import emitter
from ee.usage.services.unsent_usage import UnsentUsage

pytestmark = pytest.mark.django_db


class FakeRedis:
    """The usage stream, away while its error is set."""

    def __init__(self):
        self.stream = []
        self.error = None

    def xadd(self, key, fields, maxlen=None):
        if self.error is not None:
            raise self.error
        self.stream.append(fields)

    def go_away(self):
        self.error = redis.ConnectionError("refused")

    def come_back(self):
        """Without its data. What it holds here was counted before."""
        cache.clear()
        self.error = None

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
    monkeypatch.setattr(emitter, "_get_stream_redis", lambda: fake)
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


@pytest.mark.parametrize("away_first", [False, True])
def test_a_redis_that_comes_back_empty_does_not_count_twice(server, org, away_first):
    """Reported or waiting when Redis lost its data, the batch comes once more."""
    if away_first:
        server.go_away()
    ingest_request_logs(_batch(org, 5))
    server.come_back()
    ingest_request_logs([*_batch(org, 5), *_batch(org, 2, "new")])

    assert _all_sent()
    assert server.counted(org) == 7


@pytest.mark.django_db(transaction=True)
def test_a_batch_that_comes_twice_at_the_same_moment(server, org):
    batch, start = _batch(org, 40), threading.Barrier(4)

    def deliver(logs):
        try:
            start.wait(timeout=30)
            ingest_request_logs(logs)
        finally:
            connections.close_all()

    threads = [
        threading.Thread(target=deliver, args=(logs,))
        for logs in (batch, batch[::-1], batch[10:], batch[:30])
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert _all_sent()
    assert server.counted(org) == 40


def test_nothing_is_counted_while_the_database_does_not_answer(server, org):
    """The gateway gets an error and sends the batch again."""
    with (
        patch.object(request_metrics, "_take", side_effect=OperationalError("gone")),
        pytest.raises(OperationalError),
    ):
        ingest_request_logs(_batch(org, 5))
    assert server.stream == []

    ingest_request_logs(_batch(org, 5))
    assert server.counted(org) == 5


def test_a_request_id_that_is_no_text_is_counted_too(server, org):
    for _ in range(2):
        ingest_request_logs([_entry(org, "\ud800"), *_batch(org, 2)])
    assert server.counted(org) == 3


def test_requests_are_forgotten_after_a_day(server, org, monkeypatch):
    """The oldest first, a limited number at a time, and not with every batch."""
    now = timezone.now()
    for minutes in (1, 2, 3, 4, 5):
        AgentccCountedRequest.objects.create(
            id=uuid4(), counted_at=now - timedelta(days=1, minutes=minutes)
        )
    monkeypatch.setattr(request_metrics, "TIDY_AT_MOST", 3)
    monkeypatch.setattr(request_metrics, "_tidied_at", float("-inf"))

    def old():
        rows = AgentccCountedRequest.objects.filter(counted_at__lt=now)
        return sorted(round((now - r.counted_at).total_seconds() / 60) for r in rows)

    ingest_request_logs(_batch(org, 2))
    assert old() == [1441, 1442]

    ingest_request_logs(_batch(org, 2, "next"))
    assert old() == [1441, 1442]

    monkeypatch.setattr(request_metrics, "_tidied_at", float("-inf"))
    ingest_request_logs(_batch(org, 2, "later"))
    assert old() == []
    assert AgentccCountedRequest.objects.count() == 6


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
