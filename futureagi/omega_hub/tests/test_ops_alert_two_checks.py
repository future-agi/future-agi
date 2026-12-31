"""Two operations checks at the same moment keep one row for one alert.

Every check is a real transaction."""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import pytest
from django.db import connections
from django.utils import timezone

from omega_hub.models import EmailOutbox, EmailOutboxStatus
from omega_hub.services import notify
from omega_hub.tests.test_yank_with_unlist import _overlapping

pytestmark = [pytest.mark.integration, pytest.mark.django_db(transaction=True)]


def _alert(message: str) -> dict:
    return {"id": "checker_stalled", "message": message}


def _retain(message: str):
    # Not through ops_alert: it logs a failed write, and one row would be left all
    # the same.
    return lambda: notify._retain_unrouted_alert(_alert(message))


def test_two_checks_retain_one_row_for_the_same_alert():
    _overlapping(_retain("first check"), _retain("second check"))

    row = EmailOutbox.objects.get(template=notify.UNROUTED_ALERT_TEMPLATE)
    assert row.status == EmailOutboxStatus.DEAD
    assert row.recipients == []
    assert row.body.startswith("second check")


def test_checks_that_start_together_retain_one_row():
    workers = 4
    start = threading.Barrier(workers)

    def check(number: int) -> None:
        try:
            start.wait(timeout=10)
            _retain(f"check {number}")()
        finally:
            connections.close_all()

    with ThreadPoolExecutor(workers) as pool:
        for done in [pool.submit(check, number) for number in range(workers)]:
            done.result(timeout=20)

    assert EmailOutbox.objects.count() == 1


def test_a_page_waits_for_a_check_that_found_no_route(monkeypatch):
    """The route is set while another check still retains the alert: one email."""
    monkeypatch.setattr(notify, "ops_recipients", lambda: ["ops@example.com"])
    monkeypatch.setattr(notify.outbox, "dispatch", lambda row_id: True)

    _, paged = _overlapping(
        _retain("no route yet"), lambda: notify.ops_alert(_alert("routed"))
    )

    assert paged is True
    row = EmailOutbox.objects.get(template=notify.UNROUTED_ALERT_TEMPLATE)
    assert row.status == EmailOutboxStatus.PENDING
    assert row.recipients == ["ops@example.com"]
    assert row.body.startswith("routed")


def test_a_check_that_found_no_route_waits_for_a_page(monkeypatch):
    """The other order: the page is queued first, so the late check adds nothing."""
    dispatched = []
    monkeypatch.setattr(notify, "ops_recipients", lambda: ["ops@example.com"])
    monkeypatch.setattr(notify.outbox, "dispatch", dispatched.append)

    paged, _ = _overlapping(
        lambda: notify.ops_alert(_alert("routed")), _retain("no route yet")
    )

    assert paged is True
    row = EmailOutbox.objects.get()
    assert row.status == EmailOutboxStatus.PENDING
    assert row.recipients == ["ops@example.com"]
    assert row.body.startswith("routed")
    assert notify.replay_unrouted_ops_alerts() == 0
    assert dispatched == [str(row.pk)]


def test_a_check_that_found_no_route_waits_for_a_replay(monkeypatch):
    """The replay holds the retained row, not the alert's lock: still one email."""
    dispatched = []
    monkeypatch.setattr(notify, "ops_recipients", lambda: ["ops@example.com"])
    monkeypatch.setattr(notify.outbox, "dispatch", dispatched.append)
    _retain("no route yet")()

    replayed, _ = _overlapping(
        notify.replay_unrouted_ops_alerts, _retain("still no route")
    )

    assert replayed == 1
    row = EmailOutbox.objects.get()
    assert row.status == EmailOutboxStatus.PENDING
    assert row.recipients == ["ops@example.com"]
    assert row.body.startswith("no route yet")
    assert dispatched == [str(row.pk)]


@pytest.mark.parametrize(
    ("status", "age_minutes", "retained"),
    [
        (EmailOutboxStatus.PENDING, 5, 0),
        (EmailOutboxStatus.PENDING, 90, 0),
        (EmailOutboxStatus.SENDING, 90, 0),
        (EmailOutboxStatus.SENT, 5, 0),
        (EmailOutboxStatus.SENT, 90, 1),
        (EmailOutboxStatus.DEAD, 5, 1),
        (EmailOutboxStatus.DEAD, 90, 1),
    ],
)
def test_an_earlier_page_decides_whether_the_alert_is_retained(
    status, age_minutes, retained
):
    earlier = EmailOutbox.objects.create(
        template=notify.UNROUTED_ALERT_TEMPLATE,
        recipients=["ops@example.com"],
        subject=notify.alert_subject("checker_stalled"),
        body="earlier page",
        status=status,
    )
    queued_at = timezone.now() - timedelta(minutes=age_minutes)
    EmailOutbox.objects.filter(pk=earlier.pk).update(created_at=queued_at)

    _retain("no route now")()

    rows = EmailOutbox.objects.exclude(pk=earlier.pk)
    expected = [(EmailOutboxStatus.DEAD, [])] * retained
    assert [(row.status, row.recipients) for row in rows] == expected
    earlier.refresh_from_db()
    assert earlier.status == status
    assert earlier.recipients == ["ops@example.com"]
    assert earlier.body == "earlier page"
    assert earlier.created_at == queued_at


def test_a_page_for_another_alert_does_not_stop_the_retention():
    other = EmailOutbox.objects.create(
        template=notify.UNROUTED_ALERT_TEMPLATE,
        recipients=["ops@example.com"],
        subject=notify.alert_subject("storage_unprovisioned"),
        body="another alert",
    )

    _retain("no route now")()

    row = EmailOutbox.objects.exclude(pk=other.pk).get()
    assert row.status == EmailOutboxStatus.DEAD
    assert row.recipients == []
