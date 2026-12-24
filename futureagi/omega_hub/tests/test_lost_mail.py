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
    for attempt in range(1, outbox.MAX_ATTEMPTS + 1):
        # Every attempt but the last leaves the email waiting, and pages nobody.
        assert "omega_hub_email_dead" not in _ids()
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
    assert (alert["lastHour"], alert["waitingForReplay"]) == (1, 1)

    assert ops.page([alert]) == 1
    page = EmailOutbox.objects.get(template="ops_alert")
    assert "omega_hub_outbox" in page.body
    # Neither the address nor the reason of the failure goes into another email.
    assert ADDRESS not in page.body and "mail server" not in page.body
    assert ops.page([alert]) == 0  # once an hour

    # An old one still counts until it is replayed, but does not page again.
    assert "omega_hub_email_dead" not in _ids(now=row.created_at + timedelta(hours=2))
    assert metrics.snapshot()["omega_hub_email_outbox_dead"] == 1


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
