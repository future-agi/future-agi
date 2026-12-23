"""Usage reported while Redis is away is counted when Redis is back."""

import json
import os
import threading
import time
from unittest.mock import patch

import pytest
import redis

from ee.usage.schemas.events import UsageEvent
from ee.usage.services import emitter
from ee.usage.services.unsent_usage import UnsentUsage


class FakeRedis:
    """Takes stream entries, or fails with ``error`` while one is set."""

    def __init__(self):
        self.entries = []
        self.error = None
        self.tries = 0

    def xadd(self, key, fields, maxlen=None):
        self.tries += 1
        if self.error is not None:
            raise self.error
        self.entries.append(fields)


@pytest.fixture
def server(monkeypatch, settings):
    settings.USAGE_EVENTS_ENABLED = True
    fake = FakeRedis()
    monkeypatch.setattr(emitter, "get_redis", lambda: fake)
    monkeypatch.setattr(emitter, "_consumer_started", True)
    unsent = UnsentUsage(emitter._unsent.send, first_wait=0.01, longest_wait=0.02)
    monkeypatch.setattr(emitter, "_unsent", unsent)
    yield fake
    unsent.forget()


def _event(number=0):
    return UsageEvent(
        org_id="org-1",
        event_type="gateway_request",
        amount=number,
        properties={"workspace_id": "ws-1"},
    )


def _wait_for(condition, seconds=5.0):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if condition():
            return True
        time.sleep(0.01)
    return False


def test_usage_reported_while_redis_is_away_arrives_when_it_is_back(server):
    events = [_event(number) for number in range(100)]
    for event in events[:30]:
        emitter.emit(event)
    server.error = redis.ConnectionError("Connection refused")
    for event in events[30:70]:
        emitter.emit(event)
    server.error = None
    for event in events[70:]:
        emitter.emit(event)

    assert _wait_for(lambda: len(server.entries) >= 100), len(server.entries)
    arrived = {entry["event_id"]: entry for entry in server.entries}
    assert set(arrived) == {event.event_id for event in events}
    late = arrived[events[50].event_id]
    assert late["timestamp"] == events[50].model_dump(mode="json")["timestamp"]
    assert late["amount"] == "50.0"
    assert json.loads(late["properties"]) == {"workspace_id": "ws-1"}


@pytest.mark.parametrize(
    "error",
    [
        redis.TimeoutError("Timeout reading from socket"),
        redis.BusyLoadingError("Redis is loading the dataset in memory"),
        redis.exceptions.ReadOnlyError("You can't write against a read only replica."),
        redis.exceptions.OutOfMemoryError("command not allowed when used memory"),
        redis.ResponseError("MISCONF Redis is configured to save RDB snapshots"),
        ConnectionResetError("Connection reset by peer"),
    ],
    ids=lambda error: type(error).__name__,
)
def test_every_error_of_redis_is_waited_for(server, error):
    server.error = error
    event = _event()
    emitter.emit(event)
    # The queue tries again too and is refused, so the event has to stay in it.
    assert _wait_for(lambda: server.tries >= 3)
    assert server.entries == []
    server.error = None
    assert _wait_for(lambda: server.entries)
    assert [entry["event_id"] for entry in server.entries] == [event.event_id]


def test_the_alarm_says_whether_the_event_is_kept(server, monkeypatch):
    unsent = UnsentUsage(emitter._unsent.send, max_kept=1, first_wait=60)
    monkeypatch.setattr(emitter, "_unsent", unsent)
    server.error = redis.ConnectionError("Connection refused")
    with patch.object(emitter, "capture_message") as alarm:
        emitter.emit(_event(1))
        emitter.emit(_event(2))
    unsent.forget()
    calls = [call.kwargs for call in alarm.call_args_list]
    assert [call["context"]["billing"]["kept"] for call in calls] == [True, False]
    assert {call["tags"]["alarm"] for call in calls} == {"emit_failed_total"}


def test_an_error_that_is_not_from_redis_is_not_repeated(server):
    server.error = ValueError("not an error of Redis")
    with patch.object(emitter, "capture_message") as alarm:
        emitter.emit(_event())
    assert alarm.call_args.kwargs["context"]["billing"]["kept"] is False
    time.sleep(0.1)
    assert server.tries == 1


def test_one_thread_sends_the_events_in_their_order():
    sent, away = [], threading.Event()
    away.set()

    def send(fields):
        if away.is_set():
            raise redis.ConnectionError("Connection refused")
        sent.append((fields["event_id"], threading.current_thread().ident))

    unsent = UnsentUsage(send, first_wait=0.01, longest_wait=0.02)
    for number in range(50):
        assert unsent.keep({"event_id": number})
    away.clear()
    assert _wait_for(lambda: len(sent) == 50)
    assert [number for number, _ in sent] == list(range(50))
    assert len({thread for _, thread in sent}) == 1
    # The thread ends when the queue is empty; the next outage gets a new one.
    assert _wait_for(lambda: unsent._thread is None)
    unsent.keep({"event_id": 50})
    assert _wait_for(lambda: len(sent) == 51)


def test_the_end_of_the_process_sends_what_it_can():
    sent = []
    unsent = UnsentUsage(sent.append, first_wait=60)
    unsent.keep({"org_id": "org-1", "event_type": "gateway_request", "amount": "1"})
    unsent.close()
    assert len(sent) == 1


def test_the_end_of_the_process_reports_what_is_lost():
    def send(fields):
        raise redis.ConnectionError("Connection refused")

    unsent = UnsentUsage(send, first_wait=60)
    for org_id, amount in (("org-1", "1.5"), ("org-1", "2"), ("org-2", "4")):
        unsent.keep(
            {"org_id": org_id, "event_type": "gateway_request", "amount": amount}
        )
    with patch("ee.usage.services.unsent_usage.capture_message") as alarm:
        unsent.close()
    assert alarm.call_args.kwargs["tags"] == {"alarm": "emit_failed_total"}
    assert alarm.call_args.kwargs["context"]["billing"] == {
        "events": 3,
        "lost": [
            {"org_id": "org-1", "event_type": "gateway_request", "amount": 3.5},
            {"org_id": "org-2", "event_type": "gateway_request", "amount": 4.0},
        ],
    }


def test_a_forked_child_leaves_the_events_to_its_parent():
    unsent = UnsentUsage.of_this_process(lambda fields: None)
    # No thread runs here, so nothing takes the event out during the test.
    unsent._events.append({"event_id": "1"})
    child = os.fork()
    if child == 0:
        os._exit(len(unsent._events))
    _, status = os.waitpid(child, 0)
    left_in_parent = len(unsent._events)
    unsent.forget()
    assert os.waitstatus_to_exitcode(status) == 0
    assert left_in_parent == 1
