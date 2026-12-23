"""An email that is given up after every attempt is counted, logged as an error and paged."""

from datetime import timedelta

import pytest
from django.core.cache import cache
from django.utils import timezone

from omega_hub.models import EmailOutbox
from omega_hub.services import metrics, ops, outbox

pytestmark = pytest.mark.django_db
ADDRESS = "publisher@example.com"


def _refuse(*args, **kwargs):
    raise OSError("the mail server is away")


def _give_up(world, template="approved"):
    row = outbox.enqueue(
        template=template,
        recipients=[ADDRESS],
        subject="Approved",
        body="Your version is live.",
    )
    now = timezone.now()
    before = metrics.snapshot()["omega_hub_email_outbox_dead"]
    for attempt in range(1, outbox.MAX_ATTEMPTS + 1):
        # Every attempt but the last leaves the email waiting, and pages nobody.
        assert before == metrics.snapshot()["omega_hub_email_outbox_dead"]
        now += timedelta(hours=1)
        status = outbox.deliver_one(str(row.pk), send=_refuse, now=now)
        assert status == ("dead" if attempt == outbox.MAX_ATTEMPTS else "pending")
    EmailOutbox.objects.filter(pk=row.pk).update(dead_at=timezone.now())
    return row


def _ids(**kwargs) -> list[str]:
    return [alert["id"] for alert in ops.alerts(**kwargs)]


def test_an_email_that_is_given_up_pages_the_maintainers(world):
    cache.clear()
    assert metrics.snapshot()["omega_hub_email_outbox_dead"] == 0
    row = _give_up(world)
    assert metrics.snapshot()["omega_hub_email_outbox_dead"] == 1
    alert = next(a for a in ops.alerts() if a["id"] == "omega_hub_email_dead")
    assert (alert["sinceLastPage"], alert["waitingForReplay"]) == (1, 1)

    assert ops.page([alert]) == 1
    page = EmailOutbox.objects.get(template="ops_alert")
    assert "omega_hub_outbox" in page.body
    # Neither the address nor the reason of the failure goes into another email.
    assert ADDRESS not in page.body and "mail server" not in page.body
    assert ops.page([alert]) == 0  # once an hour

    # Once the page arrived the email still counts until it is replayed, but pages no more.
    _arrive(page)
    assert "omega_hub_email_dead" not in _ids()
    assert metrics.snapshot()["omega_hub_email_outbox_dead"] == 1

    # One that is lost right after that page is named by the next one.
    _give_up(world)
    alert = next(a for a in ops.alerts() if a["id"] == "omega_hub_email_dead")
    assert (alert["sinceLastPage"], alert["waitingForReplay"]) == (1, 2)


def test_after_a_long_outage_somebody_is_told(world):
    cache.clear()
    _give_up(world)
    assert ops.page([a for a in ops.alerts() if a["id"] == "omega_hub_email_dead"]) == 1
    # Mail is away for so long that the page is lost too.
    page = EmailOutbox.objects.get(template="ops_alert")
    page.status, page.dead_at = "dead", timezone.now()
    page.save()
    cache.clear()  # the pause of an hour between two pages is over
    later = timezone.now() + timedelta(hours=9)
    again = [a for a in ops.alerts(now=later) if a["id"] == "omega_hub_email_dead"]
    assert ops.page(again) == 1
    _arrive(EmailOutbox.objects.get(template="ops_alert", status="pending"))
    assert "omega_hub_email_dead" not in _ids(now=later)


def _arrive(page) -> None:
    assert outbox.deliver_one(str(page.pk), send=lambda *a, **k: None) == "sent"


def test_a_page_that_cannot_be_sent_does_not_page(world):
    _give_up(world, template="ops_alert")
    assert metrics.snapshot()["omega_hub_email_outbox_dead"] == 1
    assert "omega_hub_email_dead" not in _ids()


def test_only_the_last_attempt_is_an_error(world, monkeypatch):
    seen = []
    for level in ("warning", "error"):
        monkeypatch.setattr(
            outbox.logger,
            level,
            lambda event, level=level, **_: seen.append((level, event)),
        )
    _give_up(world)
    retries = [("warning", "omega_hub_email_retry")] * (outbox.MAX_ATTEMPTS - 1)
    assert [s for s in seen if "email" in s[1]] == [
        *retries,
        ("error", "omega_hub_email_dead"),
    ]
