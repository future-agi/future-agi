"""Two operations checks at the same moment keep one row for one alert: two real transactions."""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from django.db import connections

from omega_hub.models import EmailOutbox, EmailOutboxStatus
from omega_hub.services import notify
from omega_hub.tests.test_yank_with_unlist import _overlapping

pytestmark = [pytest.mark.integration, pytest.mark.django_db(transaction=True)]


def _alert(message: str) -> dict:
    return {"id": "checker_stalled", "message": message}


def _retain(message: str):
    # Not through ops_alert: it logs a failed write, and one row would be left all the same.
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
    """The route is configured while another check still retains the alert: one email."""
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
