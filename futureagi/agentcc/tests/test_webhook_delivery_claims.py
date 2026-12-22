"""Webhook deliveries are sent once, oldest first, and not a day late."""

import time
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.db import connections
from django.utils import timezone

from agentcc.models.webhook import AgentccWebhook, AgentccWebhookEvent
from agentcc.services import webhook_delivery
from agentcc.services.webhook_delivery import (
    DELIVERY_LEASE,
    MAX_EVENT_AGE,
    WEBHOOK_TOO_OLD,
    deliver_webhook_events,
    fail_stale_webhook_events,
    shown_delivery_error,
)
from tfc.temporal.schedules.agentcc_alerts import (
    deliver_agentcc_webhook_events_activity,
)

pytestmark = [pytest.mark.integration, pytest.mark.django_db]

START = "tfc.temporal.drop_in.runner.start_activity"


@pytest.fixture
def receiver():
    """A webhook endpoint: what it was sent, how it answers and how slowly."""
    state = SimpleNamespace(sent=[], status=200, seconds=0, on_post=None)

    class _Session:
        def post(self, url, data, **kwargs):
            state.sent.append(data)
            if state.on_post:
                state.on_post()
            time.sleep(state.seconds)
            return SimpleNamespace(status_code=state.status, close=lambda: None)

        def close(self):
            pass

    with (
        patch.object(webhook_delivery, "ensure_public_http_url"),
        patch.object(
            webhook_delivery, "build_ssrf_safe_session", lambda *_: _Session()
        ),
    ):
        yield state


@pytest.fixture
def make_event(organization):
    webhook = AgentccWebhook.no_workspace_objects.create(
        organization=organization,
        name="hook",
        url="https://hooks.example.com/x",
        events=["request.completed"],
    )

    def _make(name="event", age=timedelta(0), **fields):
        event = AgentccWebhookEvent.no_workspace_objects.create(
            organization=organization,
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


def test_a_sender_that_lost_its_claim_stores_nothing(receiver, make_event):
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


# --- Order and age ------------------------------------------------------------


def test_the_oldest_event_is_sent_first(receiver, make_event):
    make_event("new")
    make_event("old", age=timedelta(hours=3))
    make_event("middle", age=timedelta(hours=1))

    deliver_webhook_events(limit=2)

    assert receiver.sent == ['"old"', '"middle"']


def test_a_run_starts_no_post_after_its_time_is_up(receiver, make_event):
    make_event("first", age=timedelta(minutes=1))
    make_event("second")
    receiver.seconds = 0.2

    deliver_webhook_events(max_seconds=0.1)

    assert receiver.sent == ['"first"']


def test_the_schedule_fails_events_due_over_a_day_ago(receiver, make_event):
    day_ago = timezone.now() - MAX_EVENT_AGE - timedelta(minutes=1)
    never_sent = make_event("never", age=timedelta(days=9))
    retry_lost = make_event("lost", age=timedelta(days=9), next_retry_at=day_ago)
    # Created long ago, but due only now.
    due_now = make_event("due", age=timedelta(days=9), next_retry_at=timezone.now())
    recent = make_event("recent", age=timedelta(hours=23))

    result = _run_schedule()

    assert result == {"delivered": 2, "failed": 0, "too_old": 2}
    assert receiver.sent == ['"due"', '"recent"']
    for event in (never_sent, retry_lost, due_now, recent):
        event.refresh_from_db()
    for event in (never_sent, retry_lost):
        assert event.status == AgentccWebhookEvent.FAILED
        assert shown_delivery_error(event.last_error) == WEBHOOK_TOO_OLD
    assert due_now.status == recent.status == AgentccWebhookEvent.DELIVERED


def test_a_send_outside_the_schedule_leaves_too_old_events(
    receiver, make_event, organization
):
    old = make_event("old", age=timedelta(days=2))
    make_event("new")

    deliver_webhook_events(org_id=organization.id)

    assert receiver.sent == ['"new"']
    old.refresh_from_db()
    assert old.status == AgentccWebhookEvent.PENDING


def test_too_old_events_are_failed_in_bounded_steps(make_event):
    for n in range(3):
        make_event(f"old{n}", age=timedelta(days=2))

    with patch.object(webhook_delivery, "STALE_EVENTS_PER_CALL", 2):
        assert [fail_stale_webhook_events() for _ in range(3)] == [2, 1, 0]


# --- Try again ----------------------------------------------------------------


def _retry(client, event):
    return client.post(f"/agentcc/webhook-events/{event.id}/retry/")


def test_try_again_sends_a_too_old_event(auth_client, receiver, make_event):
    event = make_event(age=timedelta(days=9))
    fail_stale_webhook_events()

    with patch(START) as start:
        response = _retry(auth_client, event)

    assert response.status_code == 200
    assert response.json()["result"]["status"] == AgentccWebhookEvent.PENDING
    ((name,), options) = start.call_args
    assert name == "deliver_agentcc_webhook_event_activity"
    assert options["args"] == (str(event.id),)

    # Not failed again for its age, and sent.
    assert fail_stale_webhook_events() == 0
    assert deliver_webhook_events(event_ids=[event.id]) == {"delivered": 1, "failed": 0}


def test_try_again_is_kept_when_the_start_fails(auth_client, receiver, make_event):
    event = make_event(status=AgentccWebhookEvent.FAILED)

    with patch(START, side_effect=RuntimeError("temporal is down")):
        assert _retry(auth_client, event).status_code == 200

    # The schedule sends it.
    assert _run_schedule()["delivered"] == 1


def test_try_again_during_a_post_does_not_send_twice(auth_client, receiver, make_event):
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
