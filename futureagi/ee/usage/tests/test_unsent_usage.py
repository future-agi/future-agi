"""Usage reported while Redis is away is counted when Redis is back."""

import json
import os
import socket
import threading
import time
from unittest.mock import patch
from uuid import uuid4

import pytest
import redis
from django.test import override_settings

from ee.usage.schemas.events import UsageEvent
from ee.usage.services import emitter, unsent_usage
from ee.usage.services.unsent_usage import Unsent, UnsentUsage

REAL_STREAM_REDIS = emitter._get_stream_redis.__wrapped__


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
    monkeypatch.setattr(emitter, "_get_stream_redis", lambda: fake)
    monkeypatch.setattr(emitter, "_consumer_started", True)
    unsent = UnsentUsage(first_wait=0.01, longest_wait=0.02)
    monkeypatch.setattr(emitter, "_unsent", unsent)
    yield fake
    unsent.close()


def _event(number=0):
    return UsageEvent(
        event_id=str(uuid4()),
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


def test_work_that_runs_again_is_counted_once(server):
    """It reports its usage again, under the id it was given."""
    event = _event(5)
    emitter.emit(event)
    server.error = redis.ConnectionError("Connection refused")
    for _ in range(3):
        emitter.emit(event.model_copy())
    server.error = None

    assert _wait_for(lambda: len(server.entries) == 4)
    assert {entry["event_id"] for entry in server.entries} == {event.event_id}


def test_an_event_without_an_id_of_its_own_is_not_kept(server):
    """Work that runs again would report it under another id, and be charged twice."""
    server.error = redis.ConnectionError("Connection refused")
    with patch.object(emitter, "capture_message") as alarm:
        emitter.emit(UsageEvent(org_id="org-1", event_type="gateway_request"))
    assert alarm.call_args.kwargs["context"]["billing"]["kept"] is False
    assert not emitter._unsent._waiting


@pytest.fixture
def silent(server, monkeypatch):
    """Redis takes the bytes and never answers, for the seconds given."""
    with socket.create_server(("127.0.0.1", 0)) as listener:

        def _silent(seconds):
            monkeypatch.setattr(emitter, "STREAM_TIMEOUT_SECONDS", seconds)
            url = f"redis://127.0.0.1:{listener.getsockname()[1]}/0"
            with override_settings(REDIS_URL=url):
                client = REAL_STREAM_REDIS()
            monkeypatch.setattr(emitter, "_get_stream_redis", lambda: client)
            return listener

        yield _silent


def test_a_report_that_gets_no_answer_waits_in_the_queue(server, silent, monkeypatch):
    """The caller must not hang."""
    silent(0.1)
    event, start = _event(3), time.monotonic()
    emitter.emit(event)
    assert time.monotonic() - start < 2
    assert len(emitter._unsent._waiting) == 1

    monkeypatch.setattr(emitter, "_get_stream_redis", lambda: server)
    assert _wait_for(lambda: server.entries)
    assert [entry["event_id"] for entry in server.entries] == [event.event_id]


@pytest.mark.parametrize(
    "event",
    [_event(3), UsageEvent(org_id="org-1", event_type="gateway_request", amount=3)],
    ids=["with an id", "without an id"],
)
def test_the_end_reports_what_still_gets_no_answer(silent, monkeypatch, event):
    """The process ends while a thread waits for the answer: the event is in no queue
    yet, and nobody is left to put it there."""
    listener = silent(30)
    monkeypatch.setattr(unsent_usage, "EXIT_WAIT_SECONDS", 0.2)
    reporter = threading.Thread(target=emitter.emit, args=(event,), daemon=True)
    reporter.start()
    connection, _ = listener.accept()
    assert connection.recv(1)

    start = time.monotonic()
    with patch.object(unsent_usage, "capture_message") as alarm:
        emitter.close_unsent_usage()
        emitter.close_unsent_usage()
    took = time.monotonic() - start
    connection.close()
    reporter.join(5)

    assert took < 2
    alarm.assert_called_once()
    assert alarm.call_args.kwargs["tags"] == {"alarm": "emit_failed_total"}
    assert alarm.call_args.kwargs["context"]["billing"] == {
        "events": 1,
        "lost": [{"org_id": "org-1", "event_type": "gateway_request", "amount": 3.0}],
    }


def test_the_end_waits_for_an_answer_that_comes(server, monkeypatch):
    asked, take = threading.Event(), server.xadd

    def slowly(*args, **kwargs):
        asked.set()
        time.sleep(0.3)
        take(*args, **kwargs)

    monkeypatch.setattr(server, "xadd", slowly)
    threading.Thread(target=emitter.emit, args=(_event(),), daemon=True).start()
    assert asked.wait(5)

    with patch.object(unsent_usage, "capture_message") as alarm:
        emitter.close_unsent_usage()

    assert len(server.entries) == 1
    alarm.assert_not_called()


def test_who_asks_for_the_receipt_does_not_hang_either(silent):
    silent(0.1)
    start = time.monotonic()
    with patch.object(emitter, "capture_message") as alarm:
        assert emitter.emit_with_ack(_event()) is False
    assert time.monotonic() - start < 2
    alarm.assert_called_once()


def test_the_alarm_says_whether_the_event_is_kept(server, monkeypatch):
    unsent = UnsentUsage(max_kept=1, first_wait=60)
    monkeypatch.setattr(emitter, "_unsent", unsent)
    server.error = redis.ConnectionError("Connection refused")
    with patch.object(emitter, "capture_message") as alarm:
        emitter.emit(_event(1))
        emitter.emit(_event(2))
    unsent._waiting.clear()
    unsent.close()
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


def _usage(send, org_id="org-1", amount=1.0):
    return Unsent(org_id, "gateway_request", amount, send)


def test_one_thread_sends_what_waits():
    sent, away = [], threading.Event()
    away.set()

    def sender(number):
        def send():
            if away.is_set():
                raise redis.ConnectionError("Connection refused")
            sent.append((number, threading.current_thread().ident))

        return send

    unsent = UnsentUsage(first_wait=0.01, longest_wait=0.02)
    for number in range(50):
        assert unsent.keep(_usage(sender(number)))
    away.clear()
    assert _wait_for(lambda: len(sent) == 50)
    assert {number for number, _ in sent} == set(range(50))
    assert len({thread for _, thread in sent}) == 1
    # The thread ends when the queue is empty; the next outage gets a new one.
    assert _wait_for(lambda: unsent._thread is None)
    unsent.keep(_usage(sender(50)))
    assert _wait_for(lambda: len(sent) == 51)


def test_one_that_cannot_be_sent_does_not_hold_up_the_rest():
    sent = []

    def broken():
        raise redis.ConnectionError("Connection refused")

    unsent = UnsentUsage(first_wait=0.01, longest_wait=0.02)
    unsent.keep(_usage(broken))
    for number in range(5):
        unsent.keep(_usage(lambda number=number: sent.append(number)))
    assert _wait_for(lambda: len(sent) == 5)
    assert len(unsent._waiting) == 1
    unsent.close()


def test_the_end_of_the_process_sends_what_it_can():
    sent = []
    unsent = UnsentUsage(first_wait=60)
    unsent.keep(_usage(lambda: sent.append(1)))
    unsent.close()
    assert sent == [1]


def test_the_end_of_the_process_reports_what_is_lost():
    def send():
        raise redis.ConnectionError("Connection refused")

    unsent = UnsentUsage(first_wait=60)
    for org_id, amount in (("org-1", 1.5), ("org-1", 2), ("org-2", 4)):
        unsent.keep(_usage(send, org_id, amount))
    with patch("ee.usage.services.unsent_usage.capture_message") as alarm:
        unsent.close()
        unsent.close()
    alarm.assert_called_once()
    assert alarm.call_args.kwargs["tags"] == {"alarm": "emit_failed_total"}
    assert alarm.call_args.kwargs["context"]["billing"] == {
        "events": 3,
        "lost": [
            {"org_id": "org-1", "event_type": "gateway_request", "amount": 3.5},
            {"org_id": "org-2", "event_type": "gateway_request", "amount": 4.0},
        ],
    }


def test_nothing_is_kept_after_the_end():
    """Nobody would send it, so the report must not say that it waits."""
    unsent = UnsentUsage(first_wait=60)
    unsent.close()
    assert unsent.keep(_usage(lambda: None)) is False


def test_a_forked_child_leaves_the_events_to_its_parent():
    unsent = UnsentUsage.of_this_process()
    # No thread runs here, so nothing takes it out during the test.
    unsent._waiting.append(_usage(lambda: None))
    child = os.fork()
    if child == 0:
        os._exit(len(unsent._waiting))
    _, status = os.waitpid(child, 0)
    left_in_parent = len(unsent._waiting)
    unsent.forget()
    assert os.waitstatus_to_exitcode(status) == 0
    assert left_in_parent == 1
