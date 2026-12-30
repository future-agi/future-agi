"""Webhook deliveries are sent once, oldest first, and not a day late."""

import ipaddress
import re
import select
import socket
import ssl
import threading
import time
from collections import Counter
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import requests
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from django.core.cache import cache
from django.db import OperationalError, connection, connections
from django.utils import timezone

from accounts.models import Organization
from agentcc.models.webhook import AgentccWebhook, AgentccWebhookEvent
from agentcc.services import url_safety, webhook_delivery
from agentcc.services.url_safety import WEBHOOK_UNRESOLVABLE_URL_ERROR
from agentcc.services.webhook_delivery import (
    WEBHOOK_INACTIVE,
    WEBHOOK_REDIRECTED,
    deliver_webhook_events,
    shown_delivery_error,
)
from agentcc.services.webhook_hygiene import (
    DELIVERY_LEASE,
    PENDING_EXPIRED_ERROR,
    cancel_orphaned_webhook_events,
    enforce_pending_cap,
    expire_stale_pending_events,
    maintain_webhook_events,
)
from agentcc.tasks import process_webhook_events
from tfc.temporal.schedules.agentcc_webhooks import (
    deliver_agentcc_webhook_event_activity,
    deliver_agentcc_webhook_events_activity,
)
from tfc.utils import ssrf_guard
from tfc.utils.ssrf_guard import IPClass

pytestmark = [pytest.mark.integration, pytest.mark.django_db]

START = "tfc.temporal.drop_in.runner.start_activity"


@pytest.fixture
def receiver():
    """A webhook endpoint: what it was sent, how it answers and how slowly, and
    the URLs that had a POST open whenever one arrived."""
    state = SimpleNamespace(
        sent=[],
        status=200,
        error=None,
        seconds=0,
        on_post=None,
        down=set(),
        together=[],
    )
    # For the URLs that differ from the others.
    state.seconds_of, state.on_post_of, state.status_of = {}, {}, {}
    open_now: list[str] = []
    one_at_a_time = threading.Lock()

    class _Session:
        def post(self, url, data, **kwargs):
            with one_at_a_time:
                state.sent.append(data)
                open_now.append(url)
                state.together.append(list(open_now))
            try:
                if url in state.down:
                    raise requests.ConnectionError
                on_post = state.on_post_of.get(url, state.on_post)
                if on_post:
                    on_post()
                time.sleep(state.seconds_of.get(url, state.seconds))
                if state.error:
                    raise state.error
            finally:
                open_now.remove(url)
            status = state.status_of.get(url, lambda: state.status)()
            return SimpleNamespace(status_code=status, close=lambda: None)

        def close(self):
            pass

    with (
        patch.object(webhook_delivery, "ensure_public_http_url"),
        patch.object(
            webhook_delivery, "build_ssrf_safe_session", lambda *_, **__: _Session()
        ),
    ):
        yield state


@pytest.fixture
def on_this_thread(monkeypatch):
    """POSTs run on the test's own thread: an ``on_post`` that uses the database
    needs the connection that holds the test's transaction."""

    class _Pool:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc_info):
            pass

        def submit(self, call, *args):
            future: Future = Future()
            try:
                future.set_result(call(*args))
            except Exception as exc:  # noqa: BLE001 - as a pool thread does
                future.set_exception(exc)
            return future

    monkeypatch.setattr(webhook_delivery, "ThreadPoolExecutor", _Pool)


def _webhook(organization, name, url):
    return AgentccWebhook.no_workspace_objects.create(
        organization=organization, name=name, url=url, events=["request.completed"]
    )


@pytest.fixture
def make_event(organization):
    default = _webhook(organization, "hook", "https://hooks.example.com/x")

    def _make(name="event", age=timedelta(0), webhook=default, **fields):
        event = AgentccWebhookEvent.no_workspace_objects.create(
            organization=webhook.organization,
            webhook=webhook,
            event_type="request.completed",
            payload=name,
            **fields,
        )
        AgentccWebhookEvent.no_workspace_objects.filter(pk=event.pk).update(
            created_at=timezone.now() - age
        )
        event.refresh_from_db()
        return event

    return _make


def _run_schedule():
    # Without the wrapper that closes old connections: the test needs its own.
    return deliver_agentcc_webhook_events_activity._original_func()


def _run_try_again(event):
    return deliver_agentcc_webhook_event_activity._original_func(str(event.id))


def _later(delta):
    """The clock ``delta`` from now, for the delivery code."""
    return patch.object(
        webhook_delivery,
        "timezone",
        SimpleNamespace(now=lambda moment=timezone.now() + delta: moment),
    )


# --- One POST per event -------------------------------------------------------


@pytest.mark.django_db(transaction=True)
def test_two_senders_at_once_post_each_event_once(receiver, make_event):
    for n in range(4):
        make_event(f"e{n}")
    receiver.seconds = 0.2
    together = Barrier(2)

    def send():
        try:
            together.wait(timeout=20)
            return deliver_webhook_events()
        finally:
            connections.close_all()

    with ThreadPoolExecutor(2) as pool:
        results = [f.result(timeout=60) for f in [pool.submit(send), pool.submit(send)]]

    assert sorted(receiver.sent) == ['"e0"', '"e1"', '"e2"', '"e3"']
    assert sum(result["delivered"] for result in results) == 4


def test_an_event_is_sent_later_when_its_sender_died(receiver, make_event):
    event = make_event()

    def die():
        raise SystemExit

    receiver.on_post = die
    with pytest.raises(SystemExit):
        deliver_webhook_events()
    receiver.on_post = None

    event.refresh_from_db()
    assert (event.status, event.attempts) == (AgentccWebhookEvent.PENDING, 0)
    # The claim still stands: nobody else sends it yet.
    assert deliver_webhook_events() == {"delivered": 0, "failed": 0}

    with _later(DELIVERY_LEASE + timedelta(seconds=1)):
        assert deliver_webhook_events() == {"delivered": 1, "failed": 0}
    event.refresh_from_db()
    assert event.status == AgentccWebhookEvent.DELIVERED
    assert event.next_retry_at is None


def test_a_sender_that_lost_its_claim_stores_nothing(
    on_this_thread, receiver, make_event
):
    event = make_event()
    taken_until = timezone.now() + timedelta(minutes=5)
    receiver.status = 500
    receiver.on_post = lambda: AgentccWebhookEvent.no_workspace_objects.filter(
        pk=event.pk
    ).update(next_retry_at=taken_until)

    deliver_webhook_events()

    event.refresh_from_db()
    assert (event.attempts, event.last_error) == (0, "")
    assert event.next_retry_at == taken_until


def _cap_at_one(event):
    return enforce_pending_cap([event.webhook_id], max_pending=1)


def _cancel(event):
    AgentccWebhook.no_workspace_objects.update(is_active=False)
    return cancel_orphaned_webhook_events(batch_size=2)


def _expire(event):
    return expire_stale_pending_events()


@pytest.mark.parametrize("give_up", [_cap_at_one, _cancel])
def test_an_event_in_a_send_is_not_given_up(
    on_this_thread, receiver, make_event, give_up
):
    event = make_event(age=timedelta(minutes=2))
    next_oldest = make_event("next", age=timedelta(minutes=1))
    results: list[int] = []
    receiver.on_post = lambda: results.append(give_up(event))

    assert deliver_webhook_events(limit=1) == {"delivered": 1, "failed": 0}

    assert results == [1]
    event.refresh_from_db()
    next_oldest.refresh_from_db()
    assert event.status == AgentccWebhookEvent.DELIVERED
    assert next_oldest.status == AgentccWebhookEvent.DEAD_LETTER


def test_the_cap_drops_nothing_when_every_event_is_in_a_send(make_event):
    events = [make_event(f"e{n}") for n in range(3)]
    for event in events:
        assert webhook_delivery._claim(event)

    assert _cap_at_one(events[0]) == 0

    for event in events:
        event.refresh_from_db()
        assert event.status == AgentccWebhookEvent.PENDING


def test_an_event_in_a_send_does_not_stop_the_housekeeping(make_event):
    waiting = make_event("waiting", age=timedelta(minutes=1))
    assert webhook_delivery._claim(make_event("in a send"))
    AgentccWebhook.no_workspace_objects.update(is_active=False)

    assert cancel_orphaned_webhook_events(batch_size=1) == 1

    waiting.refresh_from_db()
    assert waiting.status == AgentccWebhookEvent.DEAD_LETTER


def test_a_webhook_turned_off_during_a_failed_post_gets_no_second_one(
    on_this_thread, receiver, make_event
):
    event = make_event()
    receiver.status = 500
    receiver.on_post = lambda: _cancel(event)

    deliver_webhook_events()

    event.refresh_from_db()
    assert (event.status, event.attempts) == (AgentccWebhookEvent.PENDING, 1)

    with _later(timedelta(minutes=2)):
        deliver_webhook_events()

    event.refresh_from_db()
    assert event.status == AgentccWebhookEvent.DEAD_LETTER
    assert event.last_error == WEBHOOK_INACTIVE
    assert len(receiver.sent) == 1


def _deliver(event):
    AgentccWebhookEvent.no_workspace_objects.filter(pk=event.pk).update(
        status=AgentccWebhookEvent.DELIVERED, next_retry_at=None
    )


@pytest.mark.parametrize(
    "sender, status",
    [
        (webhook_delivery._claim, AgentccWebhookEvent.PENDING),
        (_deliver, AgentccWebhookEvent.DELIVERED),
    ],
    ids=["claims", "delivers"],
)
@pytest.mark.parametrize("give_up", [_cap_at_one, _cancel, _expire])
def test_an_event_that_a_sender_takes_during_the_housekeeping_is_kept(
    make_event, give_up, sender, status
):
    """The sender acts after the event is picked and before it is updated."""
    event = make_event(age=timedelta(days=2))
    make_event("newer", next_retry_at=timezone.now() + timedelta(hours=1))
    taken = []

    def take_before_the_update(execute, sql, *args):
        if not taken and sql.startswith('UPDATE "agentcc_webhook_event"'):
            taken.append(event.pk)
            sender(event)
        return execute(sql, *args)

    with connection.execute_wrapper(take_before_the_update):
        give_up(event)

    assert taken
    event.refresh_from_db()
    assert event.status == status


# --- Order and age ------------------------------------------------------------


def test_the_oldest_event_is_sent_first(receiver, make_event):
    make_event("new")
    make_event("old", age=timedelta(hours=3))
    make_event("middle", age=timedelta(hours=1))

    deliver_webhook_events(limit=2)

    assert receiver.sent == ['"old"', '"middle"']


@pytest.mark.parametrize("run", [_run_schedule, process_webhook_events])
def test_a_run_starts_no_post_after_its_time_is_up(receiver, make_event, run):
    make_event("first", age=timedelta(minutes=1))
    make_event("second")
    spent = Counter()
    receiver.on_post = lambda: spent.update(seconds=91)
    clock = SimpleNamespace(monotonic=lambda: time.monotonic() + spent["seconds"])

    with patch.object(webhook_delivery, "time", clock):
        run()

    assert receiver.sent == ['"first"']


def test_a_dead_receiver_does_not_hold_back_another_webhook(
    receiver, make_event, organization
):
    dead = _webhook(organization, "dead", "https://dead.example.com/x")
    receiver.down.add(dead.url)
    for n in range(5):
        make_event(f"dead{n}", age=timedelta(hours=5 - n), webhook=dead)
    make_event("alive")

    result = deliver_webhook_events(limit=3)

    # Its oldest event is tried once; the others wait for the next run.
    assert sorted(receiver.sent) == ['"alive"', '"dead0"']
    assert result == {"delivered": 1, "failed": 1}
    waiting = AgentccWebhookEvent.no_workspace_objects.filter(webhook=dead, attempts=0)
    assert waiting.filter(next_retry_at__isnull=True).count() == 4


def _at_the_same_time(posts):
    """An answer that only comes when ``posts`` POSTs are open together."""
    barrier = Barrier(posts)
    return lambda: barrier.wait(timeout=10)


def _until(condition, seconds=10):
    """An answer that only comes when ``condition`` is true, at most ``seconds``
    later."""

    def wait_for_it():
        latest = time.monotonic() + seconds
        while not condition():
            assert time.monotonic() < latest
            time.sleep(0.01)

    return wait_for_it


def _until_sent(receiver, name, seconds=10):
    """An answer that only comes when the event ``name`` was sent, at most
    ``seconds`` later."""
    return _until(lambda: f'"{name}"' in receiver.sent, seconds)


def test_webhooks_are_sent_side_by_side(receiver, make_event, organization):
    other = _webhook(organization, "other", "https://other.example.com/x")
    make_event("one")
    make_event("two", webhook=other)
    receiver.on_post = _at_the_same_time(2)

    assert deliver_webhook_events() == {"delivered": 2, "failed": 0}


def test_one_webhook_has_one_post_open_at_a_time(receiver, make_event, organization):
    seconds = {"a": 0.01, "b": 0.05, "c": 0.1}
    for name in seconds:
        url = f"https://{name}.example.com/x"
        receiver.seconds_of[url] = seconds[name]
        hook = _webhook(organization, name, url)
        for n in range(4):
            make_event(f"{name}{n}", age=timedelta(minutes=4 - n), webhook=hook)

    assert deliver_webhook_events() == {"delivered": 12, "failed": 0}

    assert [urls for urls in receiver.together if len(set(urls)) < len(urls)] == []
    for name in seconds:
        sent = [data for data in receiver.sent if data.startswith(f'"{name}')]
        assert sent == [f'"{name}{n}"' for n in range(4)]


def test_the_slow_webhooks_of_one_organization_leave_room_for_another(
    receiver, make_event, organization, monkeypatch
):
    monkeypatch.setattr(webhook_delivery, "MAX_OPEN_POSTS", 3)
    monkeypatch.setattr(webhook_delivery, "MAX_OPEN_POSTS_PER_ORG", 2)
    for n in range(6):
        slow = _webhook(organization, f"slow{n}", f"https://slow{n}.example.com/x")
        make_event("slow", webhook=slow)
    neighbour = Organization.objects.create(name="Neighbour")
    hook = _webhook(neighbour, "hook", "https://neighbour.example.com/x")
    make_event("neighbour", webhook=hook)
    receiver.on_post = _until_sent(receiver, "neighbour")
    receiver.seconds = 0.05

    assert deliver_webhook_events() == {"delivered": 7, "failed": 0}

    slow_ones = [sum("//slow" in url for url in urls) for urls in receiver.together]
    assert max(slow_ones) == 2


@pytest.fixture
def slow_failures(db, monkeypatch):
    """What the runs know of slow failures. One takes 0.2 seconds here."""
    monkeypatch.setattr(webhook_delivery, "SLOW_POST_SECONDS", 0.2)
    webhook_ids = AgentccWebhook.no_workspace_objects.values_list("pk", flat=True)

    class _Known:
        def _read(self, hook):
            known = webhook_delivery._SlowFailures()
            known.read([hook.pk])
            return known

        def of(self, hook):
            return self._read(hook).of(hook.pk)

        def in_a_row(self, hook):
            return self._read(hook).in_a_row(hook.pk)

        def add(self, hook, posts):
            """``posts`` has an x for each slow failure, the newest last."""
            known = self._read(hook)
            for post in posts:
                known.count(hook.pk, post == "x")
            known.keep()

    yield _Known()
    cache.delete_many(webhook_delivery._slow_key(pk) for pk in webhook_ids)


@pytest.fixture
def slow_webhooks(receiver, make_event, slow_failures):
    """Webhooks of ``organizations``, one each, whose first event failed after a
    while. Their next event is due."""

    def _make(organizations, fails):
        hooks = []
        for n, organization in enumerate(organizations):
            url = f"https://slow{n}.example.com/x"
            hooks.append(_webhook(organization, f"slow{n}", url))
            make_event("before", webhook=hooks[n])
            receiver.seconds_of[url] = 0.2
        with patch.multiple(receiver, **fails):
            assert deliver_webhook_events()["failed"] == len(hooks)
        for hook in hooks:
            make_event("slow", webhook=hook)
        receiver.sent.clear()
        receiver.together.clear()
        return hooks

    return _make


def _organizations(count):
    return [Organization.objects.create(name=f"Other {n}") for n in range(count)]


def _most_slow_ones(receiver):
    return max(sum("//slow" in url for url in urls) for urls in receiver.together)


SLOW_FAILURES = [
    pytest.param({"error": requests.Timeout}, id="no answer"),
    pytest.param({"error": requests.ConnectionError}, id="connection closed"),
    pytest.param({"status": 504}, id="HTTP 504"),
]


@pytest.mark.parametrize("fails", SLOW_FAILURES)
def test_slow_webhooks_leave_room_for_the_others(
    receiver, make_event, slow_webhooks, monkeypatch, fails
):
    monkeypatch.setattr(webhook_delivery, "MAX_OPEN_POSTS", 3)
    monkeypatch.setattr(webhook_delivery, "SLOW_LIMITS", ((1, 2, 2),))
    for hook in slow_webhooks(_organizations(6), fails):
        receiver.on_post_of[hook.url] = _until_sent(receiver, "answered")
    make_event("answered")

    assert deliver_webhook_events() == {"delivered": 7, "failed": 0}

    assert _most_slow_ones(receiver) == 2


def test_slow_webhooks_leave_room_for_the_others_of_their_organization(
    receiver, make_event, organization, slow_webhooks, monkeypatch
):
    monkeypatch.setattr(webhook_delivery, "MAX_OPEN_POSTS_PER_ORG", 3)
    monkeypatch.setattr(webhook_delivery, "SLOW_LIMITS", ((1, 6, 2),))
    for hook in slow_webhooks([organization] * 6, {"status": 504}):
        receiver.on_post_of[hook.url] = _until_sent(receiver, "answered")
    make_event("answered")

    assert deliver_webhook_events() == {"delivered": 7, "failed": 0}

    assert _most_slow_ones(receiver) == 2


def test_a_webhook_that_fails_now_and_then_does_not_wait_for_dead_ones(
    receiver, make_event, slow_failures, organization
):
    # More of them than there are places, and none answers before the last event
    # of the other webhook was sent.
    for n, other in enumerate(_organizations(13)):
        dead = _webhook(other, f"dead{n}", f"https://dead{n}.example.com/x")
        slow_failures.add(dead, "xxxxx")
        make_event("dead", webhook=dead)
        receiver.on_post_of[dead.url] = _until_sent(receiver, "busy9")
    busy = _webhook(organization, "busy", "https://busy.example.com/x")
    for n in range(10):
        make_event(f"busy{n}", age=timedelta(minutes=10 - n), webhook=busy)

    def late_error():
        if receiver.sent.count('"busy2"') and not receiver.sent.count('"busy3"'):
            time.sleep(0.2)
            return 504
        return 200

    receiver.status_of[busy.url] = late_error

    assert deliver_webhook_events() == {"delivered": 22, "failed": 1}

    assert slow_failures.of(busy) == 0


def test_webhooks_that_answer_only_some_requests_leave_room_for_the_others(
    receiver, make_event, slow_failures, monkeypatch
):
    # More of them than there are places. The last request of each was accepted,
    # and the one before was not answered.
    for n, other in enumerate(_organizations(15)):
        slow = _webhook(other, f"slow{n}", f"https://slow{n}.example.com/x")
        slow_failures.add(slow, "x.")
        make_event("slow", webhook=slow)
    make_event("answered")
    # Every request stays open until those that may be open together are, and long
    # enough after that for one that may not.
    may_be_open = _until(
        lambda: '"answered"' in receiver.sent and _most_slow_ones(receiver) >= 6
    )
    receiver.on_post = lambda: (may_be_open(), time.sleep(0.5))

    assert deliver_webhook_events() == {"delivered": 16, "failed": 0}
    assert _most_slow_ones(receiver) == 6

    # Long after the last request without an answer they are like the others.
    receiver.together.clear()
    receiver.on_post = _until(lambda: max(map(len, receiver.together)) >= 12)
    for hook in AgentccWebhook.no_workspace_objects.filter(name__startswith="slow"):
        make_event("slow", webhook=hook)
    monkeypatch.setattr(webhook_delivery, "SLOW_LATELY_SECONDS", 0)

    assert deliver_webhook_events() == {"delivered": 15, "failed": 0}
    assert _most_slow_ones(receiver) == 12


def test_webhooks_that_work_keep_half_of_the_places(
    receiver, make_event, slow_failures
):
    # Six webhooks that work, each with an event that all of them have to be open
    # for, beside more slow ones than there are places.
    *others, last = _organizations(21)
    for n, other in enumerate(others):
        slow = _webhook(other, f"slow{n}", f"https://slow{n}.example.com/x")
        slow_failures.add(slow, "xxxxx" if n % 2 else "x.x.")
        make_event("slow", webhook=slow)
    together = _at_the_same_time(6)
    works = []
    for n, other in enumerate([*others[:5], last]):
        works.append(_webhook(other, f"works{n}", f"https://works{n}.example.com/x"))
        receiver.on_post_of[works[n].url] = together
        make_event("works", webhook=works[n])
    receiver.on_post = _until(lambda: receiver.sent.count('"works"') == 6)

    assert deliver_webhook_events() == {"delivered": 26, "failed": 0}

    assert _most_slow_ones(receiver) == 6


def test_a_webhook_with_one_late_error_in_twenty_is_not_a_slow_one(
    receiver, make_event, slow_failures, organization
):
    # 60 URLs that never answer and 40 that answer half of the time, and none of
    # them answers before the webhook that works has had all its events.
    for n, other in enumerate(_organizations(100)):
        slow = _webhook(other, f"slow{n}", f"https://slow{n}.example.com/x")
        slow_failures.add(slow, "xxxxx" if n < 60 else "x." * 8)
        make_event("slow", webhook=slow)
        receiver.on_post_of[slow.url] = _until_sent(receiver, "busy19")
    busy = _webhook(organization, "busy", "https://busy.example.com/x")
    slow_failures.add(busy, "." * 16)
    for n in range(20):
        make_event(f"busy{n}", age=timedelta(minutes=20 - n), webhook=busy)

    def one_late_error():
        if receiver.sent.count('"busy4"') and not receiver.sent.count('"busy5"'):
            time.sleep(0.2)
            return 504
        return 200

    receiver.status_of[busy.url] = one_late_error

    assert deliver_webhook_events() == {"delivered": 119, "failed": 1}


@pytest.mark.parametrize(
    ("posts", "slow"),
    [
        ("", 0),
        ("x", 1),
        ("x...", 1),
        ("x....", 0),
        ("." * 16 + "x", 0),
        ("." * 16 + "xxx", 0),
        ("." * 16 + "xxxx", 1),
        ("x...x...x...x...", 1),
        ("x" * 16 + "." * 12, 1),
        ("x" * 16 + "." * 13, 0),
        ("." * 16 + "xxxxx", 5),
        ("xxxxx.", 1),
    ],
)
def test_a_slow_webhook_has_a_quarter_of_slow_failures(
    slow_failures, organization, posts, slow
):
    hook = _webhook(organization, "hook", "https://hook.example.com/x")
    slow_failures.add(hook, posts)

    assert slow_failures.of(hook) == slow


def test_a_webhook_is_slow_for_ten_minutes_after_its_last_slow_failure(
    slow_failures, organization
):
    hook = _webhook(organization, "hook", "https://hook.example.com/x")
    slow_failures.add(hook, "xx")

    with _later(timedelta(minutes=9)):
        slow_failures.add(hook, ".")  # does not begin the time again
    with _later(timedelta(minutes=9, seconds=50)):
        assert slow_failures.of(hook) == 1
    with _later(timedelta(minutes=10, seconds=10)):
        assert slow_failures.of(hook) == 0


def test_a_webhook_that_always_works_is_written_a_few_times_only(
    slow_failures, organization
):
    hook = _webhook(organization, "hook", "https://hook.example.com/x")
    with patch.object(webhook_delivery, "cache", wraps=cache) as kept:
        for _ in range(40):
            slow_failures.add(hook, ".")

    assert kept.set_many.call_count == 16


@pytest.mark.parametrize(
    ("in_a_row", "many_together"), [([5] * 20 + [4] * 2, 4), ([4] * 22, 0)]
)
def test_a_webhook_with_many_slow_failures_in_a_row_gets_fewer_places(
    receiver, make_event, slow_failures, in_a_row, many_together
):
    # A run takes the webhooks in any order: two with 4 in a row leave four of the
    # six places to those with 5, whoever comes first.
    many = set()
    for n, (other, count) in enumerate(zip(_organizations(22), in_a_row, strict=True)):
        slow = _webhook(other, f"slow{n}", f"https://slow{n}.example.com/x")
        slow_failures.add(slow, "x" * count)
        make_event("slow", webhook=slow)
        if count >= 5:
            many.add(slow.url)
    make_event("other")
    # Every request stays open until those that may be open together are.
    receiver.on_post = _until(lambda: max(map(len, receiver.together)) >= 7)

    assert deliver_webhook_events() == {"delivered": 23, "failed": 0}

    assert _most_slow_ones(receiver) == 6
    assert max(len(many & set(urls)) for urls in receiver.together) == many_together


def test_webhooks_that_answer_only_some_requests_have_all_places_of_their_organization(
    receiver, make_event, slow_failures, organization
):
    for n in range(6):
        slow = _webhook(organization, f"slow{n}", f"https://slow{n}.example.com/x")
        slow_failures.add(slow, "x.")
        make_event("slow", webhook=slow)
    receiver.on_post = _until(lambda: max(map(len, receiver.together)) >= 4)

    assert deliver_webhook_events() == {"delivered": 6, "failed": 0}


def test_slow_failures_in_a_row_are_counted_over_the_runs(
    receiver, make_event, slow_failures, organization
):
    hook = _webhook(organization, "slow", "https://slow.example.com/x")

    def run(status, seconds):
        receiver.status, receiver.seconds = status, seconds
        make_event("event", webhook=hook)
        deliver_webhook_events()
        return slow_failures.in_a_row(hook)

    assert [run(504, 0.2), run(504, 0.2), run(200, 0.2)] == [1, 2, 0]
    assert [run(504, 0.2), run(503, 0)] == [1, 0]


def test_slow_failures_are_kept_for_a_day(receiver, slow_webhooks):
    with patch.object(webhook_delivery, "cache", wraps=cache) as kept:
        slow_webhooks(_organizations(1), {"status": 504})

    assert [call.args[1] for call in kept.set_many.call_args_list] == [24 * 60 * 60]


def test_a_webhook_that_answers_again_leaves_the_dead_ones_in_the_same_run(
    receiver, make_event, slow_webhooks, slow_failures, monkeypatch
):
    monkeypatch.setattr(webhook_delivery, "SLOW_LIMITS", ((1, 3, 3), (5, 1, 1)))
    together = _at_the_same_time(3)
    for hook in slow_webhooks(_organizations(3), {"status": 504}):
        slow_failures.add(hook, "xxxxx")
        make_event("again", webhook=hook)
        answers = iter([lambda: None, together])
        receiver.on_post_of[hook.url] = lambda answers=answers: next(answers)()

    assert deliver_webhook_events() == {"delivered": 6, "failed": 0}


def test_an_answer_that_waited_for_the_run_is_not_a_slow_one(
    receiver, make_event, slow_failures, monkeypatch
):
    one, other = (
        _webhook(organization, f"hook{n}", f"https://hook{n}.example.com/x")
        for n, organization in enumerate(_organizations(2))
    )
    make_event("one", webhook=one)
    make_event("other", webhook=other)
    storing = threading.Event()
    store = webhook_delivery._record_attempt

    def store_slowly(event, lease):
        storing.set()
        time.sleep(1.2)
        store(event, lease)

    monkeypatch.setattr(webhook_delivery, "_record_attempt", store_slowly)
    receiver.on_post_of[other.url] = lambda: storing.wait(timeout=10)
    # Its answer comes at once, but the run is busy with the other's.
    monkeypatch.setattr(webhook_delivery, "SLOW_POST_SECONDS", 1)
    receiver.status = 503

    assert deliver_webhook_events() == {"delivered": 0, "failed": 2}

    assert [slow_failures.of(one), slow_failures.of(other)] == [0, 0]


def test_a_run_asks_a_cache_that_is_away_once(receiver, slow_webhooks):
    asked = []

    class _Away:
        def __getattr__(self, name):
            asked.append(name)
            raise ConnectionError("the cache is away")

    with patch.object(webhook_delivery, "cache", _Away()):
        slow_webhooks(_organizations(3), {"status": 504})
        assert len(asked) == 1
        receiver.on_post = _at_the_same_time(3)

        assert deliver_webhook_events() == {"delivered": 3, "failed": 0}

    assert len(asked) == 2


def test_without_the_cache_a_timed_out_event_that_waits_tells_a_slow_webhook(
    receiver, make_event, slow_webhooks
):
    class _Away:
        def __getattr__(self, name):
            raise ConnectionError("the cache is away")

    hooks = slow_webhooks(_organizations(15), {"error": requests.Timeout})
    make_event("answered")
    may_be_open = _until(
        lambda: '"answered"' in receiver.sent and _most_slow_ones(receiver) >= 6
    )
    receiver.on_post = lambda: (may_be_open(), time.sleep(0.5))

    with patch.object(webhook_delivery, "cache", _Away()):
        assert deliver_webhook_events() == {"delivered": 16, "failed": 0}

    assert len(hooks) == 15
    assert _most_slow_ones(receiver) == 6


def test_an_event_that_becomes_due_during_a_slow_post_goes_out_in_the_same_run(
    receiver, make_event, organization, monkeypatch
):
    monkeypatch.setattr(webhook_delivery, "LOOK_AGAIN_SECONDS", 0.05)
    slow = _webhook(organization, "slow", "https://slow.example.com/x")
    make_event("slow", webhook=slow)
    make_event("late", next_retry_at=timezone.now() + timedelta(seconds=1))
    receiver.on_post = _until_sent(receiver, "late")

    assert deliver_webhook_events() == {"delivered": 2, "failed": 0}
    assert receiver.sent == ['"slow"', '"late"']


def _many_events(webhook, count):
    """``count`` waiting events of ``webhook``, the oldest first."""
    events = AgentccWebhookEvent.no_workspace_objects
    created = events.bulk_create(
        AgentccWebhookEvent(
            organization=webhook.organization,
            webhook=webhook,
            event_type="request.completed",
            payload=f"{webhook.name}{n}",
        )
        for n in range(count)
    )
    for n, event in enumerate(created):
        event.created_at = timezone.now() - timedelta(seconds=count - n)
    events.bulk_update(created, ["created_at"])


@pytest.fixture
def looks(monkeypatch):
    """One entry for every time a run reads events from the database."""
    found = []
    next_events = webhook_delivery._next_events

    def counted(*args):
        events = next_events(*args)
        found.append(len(events))
        return events

    monkeypatch.setattr(webhook_delivery, "_next_events", counted)
    return found


def test_a_long_queue_of_a_slow_webhook_does_not_hold_up_another(
    receiver, make_event, organization, monkeypatch, looks
):
    monkeypatch.setattr(webhook_delivery, "LOOK_AGAIN_SECONDS", 0.2)
    slow = _webhook(organization, "slow", "https://slow.example.com/x")
    receiver.seconds_of[slow.url] = 0.3
    _many_events(slow, 1000)
    make_event("late", next_retry_at=timezone.now() + timedelta(seconds=1))

    deliver_webhook_events(limit=500, max_seconds=4)

    # In the same run, and the slow webhook went on after it.
    assert '"late"' in receiver.sent[:-1]
    slow_ones = [data for data in receiver.sent if data != '"late"']
    assert slow_ones == [f'"slow{n}"' for n in range(len(slow_ones))]
    assert len(looks) <= 30


@pytest.mark.parametrize("beside", ["other organizations", "the same organization"])
def test_late_answers_take_no_turns_from_a_quick_webhook(
    receiver, make_event, organization, monkeypatch, beside
):
    """Receivers that answer late, and not so late that they count as slow."""
    if beside == "other organizations":
        monkeypatch.setattr(webhook_delivery, "MAX_OPEN_POSTS", 3)
        owners = _organizations(6)
    else:
        monkeypatch.setattr(webhook_delivery, "MAX_OPEN_POSTS_PER_ORG", 3)
        owners = [organization] * 6
    for n, owner in enumerate(owners):
        late = _webhook(owner, f"late{n}", f"https://late{n}.example.com/x")
        receiver.seconds_of[late.url] = 0.1
        _many_events(late, 8)
    _many_events(_webhook(organization, "quick", "https://quick.example.com/x"), 6)

    assert deliver_webhook_events() == {"delivered": 54, "failed": 0}

    # In turn, its last event would come after the fifth one of every other.
    assert receiver.sent.index('"quick5"') < 18


def test_a_webhook_with_late_answers_gets_its_share_of_the_time(
    receiver, organization, monkeypatch
):
    monkeypatch.setattr(webhook_delivery, "MAX_OPEN_POSTS", 1)
    late = _webhook(organization, "late", "https://late.example.com/x")
    busy = _webhook(organization, "busy", "https://busy.example.com/x")
    receiver.seconds_of.update({late.url: 0.3, busy.url: 0.03})
    _many_events(late, 3)
    _many_events(busy, 60)

    assert deliver_webhook_events() == {"delivered": 63, "failed": 0}

    # Ten events of the busy one for each late answer, not all of them first.
    assert receiver.sent.index('"late2"') < 40


def test_a_busy_webhook_at_its_limit_leaves_the_run_to_the_others(
    receiver, make_event, organization, monkeypatch, looks
):
    monkeypatch.setattr(webhook_delivery, "LOOK_AGAIN_SECONDS", 0.2)
    slow = _webhook(organization, "slow", "https://slow.example.com/x")
    busy = _webhook(organization, "busy", "https://busy.example.com/x")
    make_event("slow", webhook=slow)
    _many_events(busy, 50)
    make_event("late", next_retry_at=timezone.now() + timedelta(seconds=1))
    receiver.on_post_of[slow.url] = _until_sent(receiver, "late")

    assert deliver_webhook_events(limit=30) == {"delivered": 32, "failed": 0}

    assert receiver.sent[-1] == '"late"'
    assert len(looks) <= 30


def test_a_busy_webhook_is_sent_on_while_a_slow_post_is_open(
    receiver, make_event, organization, looks
):
    slow = _webhook(organization, "slow", "https://slow.example.com/x")
    busy = _webhook(organization, "busy", "https://busy.example.com/x")
    _many_events(busy, 50)
    make_event("slow", webhook=slow)
    # Before the next look at all webhooks.
    receiver.on_post_of[slow.url] = _until_sent(receiver, "busy49", seconds=4)

    assert deliver_webhook_events() == {"delivered": 51, "failed": 0}

    busy_ones = [data for data in receiver.sent if data != '"slow"']
    assert busy_ones == [f'"busy{n}"' for n in range(50)]
    assert len(looks) <= 6


def test_one_busy_webhook_gets_the_whole_limit(receiver, organization, looks):
    _many_events(_webhook(organization, "busy", "https://busy.example.com/x"), 50)

    assert deliver_webhook_events(limit=45) == {"delivered": 45, "failed": 0}

    assert receiver.sent == [f'"busy{n}"' for n in range(45)]
    assert len(looks) <= 6


def test_a_name_that_does_not_resolve_is_looked_up_once_per_run(
    make_event, monkeypatch
):
    looked_up = []

    def no_such_name(host, *_args, **_kwargs):
        looked_up.append(host)
        raise socket.gaierror

    monkeypatch.setattr(url_safety.socket, "getaddrinfo", no_such_name)
    events = [make_event(f"e{n}", age=timedelta(minutes=5 - n)) for n in range(3)]

    assert deliver_webhook_events() == {"delivered": 0, "failed": 1}

    assert looked_up == ["hooks.example.com"]
    for event in events:
        event.refresh_from_db()
    assert [event.attempts for event in events] == [1, 0, 0]
    assert events[0].last_error == WEBHOOK_UNRESOLVABLE_URL_ERROR
    assert shown_delivery_error(events[0].last_error) == WEBHOOK_UNRESOLVABLE_URL_ERROR


# --- A run that ends with an error --------------------------------------------


@pytest.fixture
def three_webhooks(receiver, make_event, organization):
    """Three webhooks with two events each, whose first answers come one after
    another."""
    for n in range(3):
        hook = _webhook(organization, f"h{n}", f"https://h{n}.example.com/x")
        receiver.seconds_of[hook.url] = 0.2 + n / 5
        _many_events(hook, 2)
    return AgentccWebhookEvent.no_workspace_objects


def test_a_stop_during_a_run_keeps_the_answers_and_starts_nothing_more(
    receiver, three_webhooks, monkeypatch
):
    pools = []

    class _Pool(ThreadPoolExecutor):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            pools.append(self)

    monkeypatch.setattr(webhook_delivery, "ThreadPoolExecutor", _Pool)
    all_open = _at_the_same_time(3)

    def stop():
        all_open()
        pools[0].shutdown(wait=False)

    receiver.on_post = stop

    with pytest.raises(RuntimeError, match="after shutdown"):
        deliver_webhook_events()

    assert sorted(receiver.sent) == ['"h00"', '"h10"', '"h20"']
    delivered = three_webhooks.filter(status=AgentccWebhookEvent.DELIVERED)
    assert sorted(delivered.values_list("payload", flat=True)) == ["h00", "h10", "h20"]
    # The others were not sent, and no attempt is counted.
    waiting = three_webhooks.filter(status=AgentccWebhookEvent.PENDING)
    assert list(waiting.values_list("attempts", flat=True)) == [0, 0, 0]


@pytest.mark.django_db(transaction=True)
def test_a_lost_database_connection_during_a_run_keeps_the_answers(
    receiver, three_webhooks
):
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_backend_pid()")
        pid = cursor.fetchone()[0]
    all_open = _at_the_same_time(3)

    def cut_the_connection_of_the_run():
        all_open()
        try:
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_terminate_backend(%s)", [pid])
        finally:
            connections.close_all()

    receiver.on_post = cut_the_connection_of_the_run

    with pytest.raises(OperationalError):
        deliver_webhook_events()
    # A new one for the test and its clean-up, whatever the run left behind.
    connection.close()

    assert sorted(receiver.sent) == ['"h00"', '"h10"', '"h20"']
    delivered = three_webhooks.filter(status=AgentccWebhookEvent.DELIVERED)
    assert sorted(delivered.values_list("payload", flat=True)) == ["h00", "h10", "h20"]


def test_answers_are_stored_when_the_database_comes_back(
    receiver, three_webhooks, monkeypatch
):
    refusals = 5
    store = webhook_delivery._record_attempt

    def refused_at_first(event, lease):
        nonlocal refusals
        if refusals:
            refusals -= 1
            raise OperationalError("the database is away")
        store(event, lease)

    monkeypatch.setattr(webhook_delivery, "_record_attempt", refused_at_first)
    receiver.on_post = _at_the_same_time(3)

    with pytest.raises(OperationalError):
        deliver_webhook_events()

    assert sorted(receiver.sent) == ['"h00"', '"h10"', '"h20"']
    delivered = three_webhooks.filter(status=AgentccWebhookEvent.DELIVERED)
    assert sorted(delivered.values_list("payload", flat=True)) == ["h00", "h10", "h20"]


def test_a_refused_answer_is_tried_again_when_the_next_one_comes(
    receiver, three_webhooks, monkeypatch
):
    store = webhook_delivery._record_attempt
    tries: Counter = Counter()
    stored = set()

    def refused_twice(event, lease):
        tries[event.payload] += 1
        if event.payload == "h00" and tries["h00"] <= 2:
            raise OperationalError("this one cannot be stored now")
        store(event, lease)
        stored.add(event.payload)

    monkeypatch.setattr(webhook_delivery, "_record_attempt", refused_twice)
    receiver.on_post_of["https://h1.example.com/x"] = _until(lambda: tries["h00"] == 2)
    # This request is still open when the refused answer is stored.
    receiver.on_post_of["https://h2.example.com/x"] = _until(lambda: "h00" in stored)

    with pytest.raises(OperationalError):
        deliver_webhook_events()

    delivered = three_webhooks.filter(status=AgentccWebhookEvent.DELIVERED)
    assert sorted(delivered.values_list("payload", flat=True)) == ["h00", "h10", "h20"]


def test_an_answer_that_cannot_be_stored_holds_back_no_other(
    receiver, three_webhooks, monkeypatch
):
    # The answers are tried again after one second, and the first one after two.
    monkeypatch.setattr(webhook_delivery, "STORE_AGAIN_SECONDS", 1.5)
    store = webhook_delivery._record_attempt
    tries: Counter = Counter()

    def refused(event, lease):
        tries[event.payload] += 1
        # So that a run without an end fails here and does not hang.
        if tries.total() < 30 and (event.payload != "h20" or tries["h20"] == 1):
            raise OperationalError("this one cannot be stored")
        store(event, lease)

    monkeypatch.setattr(webhook_delivery, "_record_attempt", refused)
    receiver.on_post = _at_the_same_time(3)

    with pytest.raises(OperationalError):
        deliver_webhook_events()

    delivered = three_webhooks.filter(status=AgentccWebhookEvent.DELIVERED)
    assert list(delivered.values_list("payload", flat=True)) == ["h20"]


def test_a_run_does_not_wait_for_each_answer_when_the_database_hangs(
    receiver, make_event, monkeypatch
):
    monkeypatch.setattr(webhook_delivery, "STORE_AGAIN_SECONDS", 1)
    for n, organization in enumerate(_organizations(12)):
        hook = _webhook(organization, f"h{n}", f"https://h{n}.example.com/x")
        make_event(f"h{n}", webhook=hook)
    tries = []

    def hangs(event, lease):
        tries.append(event.payload)
        time.sleep(0.5)
        raise OperationalError("no answer")

    monkeypatch.setattr(webhook_delivery, "_record_attempt", hangs)
    receiver.on_post = _at_the_same_time(12)

    with pytest.raises(OperationalError):
        deliver_webhook_events()

    # One, those of a second when the first requests ended and when the others did,
    # and one more at the end.
    assert len(tries) <= 8


def test_a_run_ends_when_the_database_stays_away(receiver, three_webhooks, monkeypatch):
    monkeypatch.setattr(webhook_delivery, "STORE_AGAIN_SECONDS", 1)
    tries: Counter = Counter()

    def refused(event, lease):
        tries[event.payload] += 1
        # So that a run without an end fails here and does not hang.
        if tries.total() < 30:
            raise OperationalError("the database is away")

    monkeypatch.setattr(webhook_delivery, "_record_attempt", refused)
    receiver.on_post = _at_the_same_time(3)

    with pytest.raises(OperationalError):
        deliver_webhook_events()

    assert set(tries) == {"h00", "h10", "h20"}
    assert tries.total() < 30


# --- One attempt --------------------------------------------------------------


def _read_request(connection):
    """One request: its head, then as much body as the head announces."""
    with connection.makefile("rb") as stream:
        head = b"".join(iter(stream.readline, b"\r\n"))
        length = re.search(rb"(?i)content-length: (\d+)", head)
        return (head + stream.read(int(length[1]) if length else 0)).decode()


@pytest.fixture
def local_receiver(monkeypatch):
    """Real HTTP servers on loopback: ``serve(answer, host, tls)`` returns a URL.
    ``answer(connection, request)`` writes the response."""
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)
    monkeypatch.setattr(url_safety, "classify_ip", lambda address: IPClass.PUBLIC)
    listeners = []

    def serve(answer, host="127.0.0.1", tls=None):
        listener = socket.create_server((host, 0))
        listeners.append(listener)

        def run():
            while True:
                try:
                    connection, _ = listener.accept()
                except OSError:
                    return
                with connection:
                    try:
                        if tls:
                            connection = tls.wrap_socket(connection, server_side=True)
                        answer(connection, _read_request(connection))
                    except OSError:
                        pass  # The sender hung up.

        threading.Thread(target=run, daemon=True).start()
        scheme = "https" if tls else "http"
        return f"{scheme}://{host}:{listener.getsockname()[1]}/hook"

    yield serve
    for listener in listeners:
        listener.close()


def _answers(status, location=None, seen=None):
    def answer(connection, request):
        if seen is not None:
            seen.append(request)
        extra = f"Location: {location}\r\n" if location else ""
        connection.sendall(
            f"HTTP/1.1 {status} X\r\n{extra}Content-Length: 0\r\n\r\n".encode()
        )

    return answer


def _trickle(connection, request):
    connection.sendall(b"HTTP/1.1 200 OK\r\nX-Slow: ")
    for _ in range(100):
        time.sleep(0.1)
        connection.sendall(b"x")


def _tunnel(connection, request):
    """Answer a CONNECT as an HTTP proxy does, then pass bytes both ways."""
    host, port = request.split()[1].split(":")
    with socket.create_connection((host, int(port))) as target:
        connection.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
        while True:
            for source in select.select([connection, target], [], [])[0]:
                data = source.recv(65536)
                if not data:
                    return
                (target if source is connection else connection).sendall(data)


@pytest.fixture
def server_tls(tmp_path, monkeypatch):
    """A certificate for 127.0.0.1 that the sender trusts."""
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "receiver")])
    now = timezone.now()
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(
            x509.SubjectAlternativeName(
                [x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]
            ),
            critical=False,
        )
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    pem = tmp_path / "receiver.pem"
    pem.write_bytes(
        certificate.public_bytes(serialization.Encoding.PEM)
        + key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    monkeypatch.setenv("REQUESTS_CA_BUNDLE", str(pem))
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(pem)
    return context


@pytest.mark.parametrize("path", ["http", "https", "https through a proxy", "redirect"])
def test_a_receiver_that_trickles_its_answer_is_cut_off_and_given_up(
    local_receiver, server_tls, make_event, organization, monkeypatch, path
):
    monkeypatch.setattr(webhook_delivery, "TOTAL_POST_SECONDS", 1)
    asked: list[str] = []

    def trickle(connection, request):
        asked.append(request)
        _trickle(connection, request)

    def proxy(connection, request):
        asked.append(request)
        _tunnel(connection, request)

    url = local_receiver(trickle, tls=server_tls if "https" in path else None)
    if path == "redirect":
        url = local_receiver(_answers(307, url))
    if "proxy" in path:
        monkeypatch.setenv("HTTPS_PROXY", local_receiver(proxy).removesuffix("/hook"))
    slow = _webhook(organization, "slow", url)
    event = make_event(webhook=slow, max_attempts=2)

    started = time.monotonic()
    assert deliver_webhook_events() == {"delivered": 0, "failed": 1}
    assert time.monotonic() - started < 5
    event.refresh_from_db()
    assert (event.status, event.attempts) == (AgentccWebhookEvent.PENDING, 1)
    assert event.last_error == "webhook_request_timeout"
    # The POST did take the path that this case names.
    methods = [request.split()[0] for request in asked]
    assert methods == (["CONNECT", "POST"] if "proxy" in path else ["POST"])

    with _later(timedelta(seconds=31)):
        assert deliver_webhook_events() == {"delivered": 0, "failed": 1}
    event.refresh_from_db()
    assert (event.status, event.attempts) == (AgentccWebhookEvent.DEAD_LETTER, 2)


def test_a_slow_name_lookup_counts_against_the_limit(
    local_receiver, make_event, monkeypatch
):
    monkeypatch.setattr(webhook_delivery, "TOTAL_POST_SECONDS", 0.5)
    release = threading.Event()
    monkeypatch.setattr(
        webhook_delivery,
        "ensure_public_http_url",
        lambda *_, **__: release.wait(10),
    )
    event = make_event()

    started = time.monotonic()
    try:
        deliver_webhook_events()
    finally:
        release.set()

    assert time.monotonic() - started < 5
    event.refresh_from_db()
    assert (event.attempts, event.last_error) == (1, "webhook_request_timeout")


@pytest.mark.parametrize("stage", ["first check", "connection"])
def test_slow_webhook_names_do_not_hold_up_other_guarded_fetches(
    make_event, monkeypatch, stage
):
    monkeypatch.setattr(webhook_delivery, "TOTAL_POST_SECONDS", 0.5)
    release = threading.Event()
    if stage == "first check":
        monkeypatch.setattr(
            webhook_delivery,
            "ensure_public_http_url",
            lambda *_, **__: release.wait(10),
        )
    else:
        monkeypatch.setattr(
            webhook_delivery,
            "ensure_public_http_url",
            lambda *_, **__: None,
        )
        monkeypatch.setattr(
            url_safety, "_checked_addresses", lambda *_, **__: release.wait(10)
        )
    shared = threading.BoundedSemaphore(1)
    monkeypatch.setattr(ssrf_guard, "_RESOLVER_SLOTS", shared)
    event = make_event()

    try:
        assert deliver_webhook_events() == {"delivered": 0, "failed": 1}
        event.refresh_from_db()
        assert event.last_error == "webhook_request_timeout"
        # The lookup still runs, and the shared slot is free.
        assert shared.acquire(blocking=False)
        shared.release()
    finally:
        release.set()


@pytest.mark.parametrize("status", [301, 302, 303])
def test_a_redirect_that_drops_the_event_is_not_a_delivery(
    local_receiver, make_event, organization, status
):
    seen: list[str] = []
    target = local_receiver(_answers(200, seen=seen))
    url = local_receiver(_answers(status, target))
    event = make_event(webhook=_webhook(organization, "moved", url))

    assert deliver_webhook_events() == {"delivered": 0, "failed": 1}

    event.refresh_from_db()
    assert seen == []
    assert event.status == AgentccWebhookEvent.FAILED
    assert event.next_retry_at is None
    assert event.last_response_code == status
    assert shown_delivery_error(event.last_error) == WEBHOOK_REDIRECTED


@pytest.mark.parametrize("status", [307, 308])
def test_a_redirect_that_keeps_the_post_is_followed(
    local_receiver, make_event, organization, status
):
    seen: list[str] = []
    target = local_receiver(_answers(200, seen=seen))
    url = local_receiver(_answers(status, target))
    event = make_event("moved", webhook=_webhook(organization, "moved", url))

    assert deliver_webhook_events() == {"delivered": 1, "failed": 0}

    event.refresh_from_db()
    assert event.status == AgentccWebhookEvent.DELIVERED
    assert seen[0].startswith("POST ")
    assert seen[0].endswith('"moved"')


@pytest.fixture(params=["a run", "Send test"])
def send(request, auth_client, make_event):
    """Both ways to send an event to a webhook: ``send(webhook)`` returns whether
    it was delivered, and the stored event."""

    def _send(webhook):
        if request.param == "a run":
            make_event(webhook=webhook)
            delivered = deliver_webhook_events() == {"delivered": 1, "failed": 0}
        else:
            response = auth_client.post(f"/agentcc/webhooks/{webhook.id}/test/")
            assert response.status_code == 200, response.json()
            delivered = response.json()["result"]["success"]
        event = AgentccWebhookEvent.no_workspace_objects.get(webhook=webhook)
        return delivered, event

    return _send


def _webhook_with_headers(organization, url):
    webhook = _webhook(organization, "moved", url)
    webhook.headers = {
        "Cookie": "a=saved-cookie",
        "Authorization": "Bearer saved-token",
        "X-API-Key": "saved-key",
        "X-Team": "saved-team",
    }
    webhook.secret = "signing-secret"
    webhook.save()
    return webhook


ALL_WEBHOOK_HEADERS = {
    "cookie",
    "authorization",
    "x-api-key",
    "x-team",
    "x-agentcc-signature",
    "content-type",
}


def _webhook_headers(request):
    """The names of the headers in ``request`` that come from the webhook."""
    names = {line.split(":")[0].lower() for line in request.splitlines()}
    return names & ALL_WEBHOOK_HEADERS


@pytest.mark.parametrize("status", [307, 308])
@pytest.mark.parametrize("target", ["same origin", "other port", "other host"])
def test_a_redirect_does_not_pass_on_the_credentials(
    local_receiver, send, organization, status, target
):
    seen: list[str] = []

    def moved(connection, request):
        seen.append(request)
        _answers(200 if len(seen) == 2 else status, "/moved")(connection, request)

    if target == "same origin":
        url = local_receiver(moved)
    else:
        host = "127.0.0.2" if target == "other host" else "127.0.0.1"
        other = local_receiver(_answers(200, seen=seen), host)
        url = local_receiver(_answers(status, other, seen=seen))

    delivered, event = send(_webhook_with_headers(organization, url))

    assert delivered
    assert event.status == AgentccWebhookEvent.DELIVERED
    first, second = seen
    assert _webhook_headers(first) == ALL_WEBHOOK_HEADERS
    if target == "same origin":
        assert _webhook_headers(second) == ALL_WEBHOOK_HEADERS - {"cookie"}
    else:
        assert _webhook_headers(second) == {"content-type"}
        assert "saved-" not in second
    # The body is the same.
    assert second.startswith("POST ")
    assert second.splitlines()[-1] == first.splitlines()[-1]


@pytest.mark.parametrize("status", [307, 308])
@pytest.mark.parametrize(
    ("url", "target", "same_origin"),
    [
        ("https://hook.example:443/a", "https://hook.example/b", True),
        ("http://hook.example/a", "http://HOOK.example:80/b", True),
        ("https://[2001:db8::a]/a", "https://[2001:DB8::A]:443/b", True),
        ("http://hook.example/a", "https://hook.example/b", False),
        ("http://hook.example:80/a", "https://hook.example:443/b", False),
        ("https://hook.example/a", "http://hook.example/b", False),
        ("https://[2001:db8::a]/a", "https://[2001:db8::b]/b", False),
        # requests connects to other.example.
        ("https://hook.example/a", r"https://other.example\@hook.example/b", False),
        # No origin can be read from these.
        ("https://hook.example/a", "https://hook.example:99999/b", False),
        ("https://hook.example:99999/a", "/b", False),
        ("https:///a", "/b", False),
    ],
)
def test_a_redirect_keeps_the_credentials_on_the_same_origin_only(
    status, url, target, same_origin
):
    headers = {
        "Content-Type": "application/json",
        "Cookie": "a=saved-cookie",
        "Authorization": "Bearer saved-token",
        "X-API-Key": "saved-key",
        "X-Agentcc-Signature": "sha256=signature",
    }
    sent: list[dict[str, str]] = []

    def post(url, headers, **kwargs):
        sent.append(headers)
        return SimpleNamespace(
            status_code=status if len(sent) == 1 else 200,
            headers={"Location": target},
            close=lambda: None,
        )

    http = SimpleNamespace(post=post)

    assert webhook_delivery.post_to_webhook(http, url, "{}", headers, 5) == 200

    kept = set(headers) - {"Cookie"} if same_origin else {"Content-Type"}
    assert sent == [headers, {name: headers[name] for name in kept}]


def test_a_redirect_back_to_the_first_origin_stays_without_the_credentials(
    local_receiver, send, organization
):
    seen: list[str] = []
    first_url: list[str] = []

    def back(connection, request):
        seen.append(request)
        _answers(307, first_url[0])(connection, request)

    other = local_receiver(back, "127.0.0.2")

    def moved(connection, request):
        seen.append(request)
        _answers(200 if len(seen) == 3 else 307, other)(connection, request)

    first_url.append(local_receiver(moved))

    delivered, _ = send(_webhook_with_headers(organization, first_url[0]))

    assert delivered
    assert [_webhook_headers(request) for request in seen] == [
        ALL_WEBHOOK_HEADERS,
        {"content-type"},
        {"content-type"},
    ]


@pytest.mark.parametrize("status", [301, 302, 303])
def test_send_test_reports_a_redirect_that_drops_the_event(
    local_receiver, auth_client, organization, status
):
    seen: list[str] = []
    target = local_receiver(_answers(200, seen=seen))
    url = local_receiver(_answers(status, target))
    webhook = _webhook(organization, "moved", url)

    response = auth_client.post(f"/agentcc/webhooks/{webhook.id}/test/")

    assert response.status_code == 200, response.json()
    assert response.json()["result"] == {
        "status_code": status,
        "success": False,
        "error": WEBHOOK_REDIRECTED,
    }
    assert seen == []
    event = AgentccWebhookEvent.no_workspace_objects.get(webhook=webhook)
    assert event.status == AgentccWebhookEvent.FAILED
    assert event.last_response_code == status
    assert event.last_error == WEBHOOK_REDIRECTED


def test_a_redirect_loop_ends(local_receiver, make_event, organization):
    seen: list[str] = []
    url = local_receiver(_answers(307, "/hook", seen=seen))
    event = make_event(webhook=_webhook(organization, "loop", url))

    deliver_webhook_events()

    event.refresh_from_db()
    assert len(seen) == 1 + webhook_delivery.MAX_REDIRECTS
    assert event.status == AgentccWebhookEvent.FAILED
    assert event.last_error == WEBHOOK_REDIRECTED


def test_a_redirect_to_a_private_address_is_refused(
    local_receiver, send, organization, monkeypatch
):
    seen: list[str] = []
    private = local_receiver(_answers(200, seen=seen), "127.0.0.2")
    url = local_receiver(_answers(307, private))
    monkeypatch.setattr(
        url_safety,
        "classify_ip",
        lambda address: IPClass.PRIVATE if address == "127.0.0.2" else IPClass.PUBLIC,
    )

    delivered, event = send(_webhook(organization, "inward", url))

    assert not delivered
    assert seen == []
    assert (event.attempts, event.last_error) == (1, "webhook_connection_error")


def test_an_unexpected_error_is_a_failed_attempt(receiver, make_event):
    event = make_event("bad", age=timedelta(minutes=1))
    make_event("good")

    def fail_once():
        receiver.on_post = None
        raise RuntimeError("a bug")

    receiver.on_post = fail_once

    assert deliver_webhook_events() == {"delivered": 1, "failed": 1}

    event.refresh_from_db()
    assert (event.status, event.attempts) == (AgentccWebhookEvent.PENDING, 1)
    assert event.last_error == "webhook_delivery_error"
    due_in = (event.next_retry_at - timezone.now()).total_seconds()
    assert 20 < due_in <= 30


def test_the_schedule_gives_up_on_events_due_over_a_day_ago(receiver, make_event):
    day_ago = timezone.now() - timedelta(hours=24, minutes=1)
    never_sent = make_event("never", age=timedelta(days=9))
    retry_lost = make_event("lost", age=timedelta(days=9), next_retry_at=day_ago)
    # Created long ago, but due only now.
    due_now = make_event("due", age=timedelta(days=9), next_retry_at=timezone.now())
    recent = make_event("recent", age=timedelta(hours=23))

    assert _run_schedule() == {"delivered": 2, "failed": 0}

    assert receiver.sent == ['"due"', '"recent"']
    for event in (never_sent, retry_lost, due_now, recent):
        event.refresh_from_db()
    for event in (never_sent, retry_lost):
        assert event.status == AgentccWebhookEvent.DEAD_LETTER
        assert shown_delivery_error(event.last_error) == PENDING_EXPIRED_ERROR
    assert due_now.status == recent.status == AgentccWebhookEvent.DELIVERED


# --- Try again ----------------------------------------------------------------


def _retry(client, event):
    return client.post(f"/agentcc/webhook-events/{event.id}/retry/")


def test_try_again_sends_an_old_event_once(auth_client, receiver, make_event):
    event = make_event(age=timedelta(days=3))
    assert expire_stale_pending_events() == 1

    with patch(START) as start:
        response = _retry(auth_client, event)

    assert response.status_code == 200
    assert response.json()["result"]["status"] == AgentccWebhookEvent.PENDING
    ((name,), options) = start.call_args
    assert name == "deliver_agentcc_webhook_event_activity"
    assert options["args"] == (str(event.id),)

    assert _run_try_again(event) == {"delivered": 1, "failed": 0}
    _run_schedule()
    assert receiver.sent == ['"event"']


@pytest.mark.parametrize(
    "answer, status",
    [(200, AgentccWebhookEvent.DELIVERED), (500, AgentccWebhookEvent.PENDING)],
)
def test_an_old_event_is_not_given_up_after_try_again(
    auth_client, receiver, make_event, answer, status
):
    event = make_event(age=timedelta(hours=25))
    assert expire_stale_pending_events() == 1
    receiver.status = answer

    # The start is lost, so the schedule sends it.
    with patch(START):
        assert _retry(auth_client, event).status_code == 200
    _run_schedule()
    maintain_webhook_events()

    assert receiver.sent == ['"event"']
    event.refresh_from_db()
    assert (event.status, event.attempts) == (status, 1)


def test_try_again_is_kept_when_the_start_fails(auth_client, receiver, make_event):
    event = make_event(status=AgentccWebhookEvent.FAILED)

    with patch(START, side_effect=RuntimeError("temporal is down")):
        assert _retry(auth_client, event).status_code == 200

    # The schedule sends it.
    assert _run_schedule()["delivered"] == 1


def test_try_again_during_a_post_does_not_send_twice(
    on_this_thread, auth_client, receiver, make_event
):
    event = make_event()

    def retry_now():
        receiver.on_post = None
        assert _retry(auth_client, event).status_code == 200
        deliver_webhook_events()

    receiver.on_post = retry_now
    with patch(START) as start:
        deliver_webhook_events()

    start.assert_not_called()
    assert receiver.sent == ['"event"']
    event.refresh_from_db()
    assert event.status == AgentccWebhookEvent.DELIVERED
