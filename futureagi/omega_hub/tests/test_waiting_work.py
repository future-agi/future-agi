"""Open reports and requests: they stay open until somebody decides, and maintainers hear of them."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from omega_hub.models import AuditEvent, EmailOutbox, Publisher, Report
from omega_hub.services import ops, support_hours, waiting
from omega_hub.tests.flows import publish

pytestmark = pytest.mark.django_db

REPORTS = "/omega-hub/v1/review/reports"
WEDNESDAY = datetime(2026, 12, 23, 10, 0, tzinfo=UTC)


def _report(world, reason="broken") -> str:
    answer = world.c.post(
        "/omega-hub/v1/reports",
        {
            "entry": "future-agi/first-agent",
            "reason": reason,
            "details": "It stops at the first step every time.",
        },
        format="json",
    )
    assert answer.status_code == 201, answer.content
    return str(Report.objects.latest("created_at").pk)


def _act(world, report_id, action, **data):
    return world.b.post(
        f"{REPORTS}/{report_id}/resolve",
        {"action": action, "note": "Does it still stop?", **data},
        format="json",
    )


def _emails(template) -> list[EmailOutbox]:
    return list(EmailOutbox.objects.filter(template=template).order_by("created_at"))


# A report whose publisher was asked ------------------------------------------------------------------


def test_asking_the_publisher_keeps_the_report_open(world):
    publish(world)
    report_id = _report(world)
    assert world.b.get(REPORTS).json()[0]["publisherAskedAt"] is None

    answer = _act(world, report_id, "ask_publisher")
    assert answer.status_code == 200, answer.content
    assert answer.json()["status"] == "open"
    (row,) = world.b.get(REPORTS).json()
    assert row["id"] == report_id and row["publisherAskedAt"]
    assert world.b.get(f"{REPORTS}?status=actioned").json() == []

    # The publisher gets the message; the reporter is told that we asked, not that we acted.
    assert "Does it still stop?" in _emails("moderation")[-1].body
    (told,) = _emails("report_asked")
    assert told.recipients == [world.carol.email]
    assert "stays open" in told.body and "Does it still stop?" not in told.body
    assert _emails("report_resolved") == []

    # A second time: the publisher hears again, the reporter does not.
    assert _act(world, report_id, "ask_publisher").status_code == 200
    assert len(_emails("report_asked")) == 1

    # Any outcome is still open to the maintainer, and closes it once.
    assert _act(world, report_id, "dismiss").json()["status"] == "dismissed"
    assert len(_emails("report_resolved")) == 1
    assert _act(world, report_id, "ask_publisher").status_code == 409


def test_asking_starts_the_security_clock_again(world):
    publish(world)
    report_id = _report(world, "security")
    Report.objects.filter(pk=report_id).update(created_at=WEDNESDAY - timedelta(days=5))

    def paged(now):
        return "omega_hub_security_report_sla" in [a["id"] for a in ops.alerts(now=now)]

    assert paged(WEDNESDAY)
    AuditEvent.objects.create(
        action=waiting.ASKED,
        target_type="report",
        target_id=report_id,
        actor_kind=AuditEvent.ActorKind.USER,
        at=WEDNESDAY,
    )
    assert not paged(WEDNESDAY + timedelta(hours=7))
    # Thursday, the same hour: eight support hours later.
    assert paged(WEDNESDAY + timedelta(days=1))


# The daily email -------------------------------------------------------------------------------------


def _sent_at(row: EmailOutbox, moment) -> None:
    EmailOutbox.objects.filter(pk=row.pk).update(created_at=moment)


def test_maintainers_get_one_email_a_support_day_while_something_is_open(world):
    publish(world)
    assert waiting.mail(now=WEDNESDAY) is False
    first = _report(world, "impersonation")
    _report(world, "broken")
    _act(world, first, "ask_publisher")
    Publisher.objects.filter(handle="c-test").update(
        verification_request="See my site."
    )

    assert waiting.mail(now=WEDNESDAY) is True
    (row,) = _emails("waiting")
    assert row.recipients == sorted({world.maint_a.email, world.maint_b.email})
    assert "2 reports (1 impersonation, 1 broken)" in row.body
    assert "1 of these waits for the publisher" in row.body
    assert "/review/reports" in row.body
    # Numbers only: nothing a customer wrote, and nobody's address.
    assert "first step" not in row.body and world.carol.email not in row.body

    _sent_at(row, WEDNESDAY)
    assert waiting.mail(now=WEDNESDAY + timedelta(hours=2)) is False
    assert waiting.mail(now=WEDNESDAY + timedelta(hours=16)) is False  # 02:00
    assert waiting.mail(now=WEDNESDAY + timedelta(days=3)) is False  # Saturday
    assert waiting.mail(now=WEDNESDAY + timedelta(days=1)) is True


def test_a_request_to_be_verified_is_enough_for_the_email(world):
    Publisher.objects.filter(handle="c-test").update(
        verification_request="See my site."
    )
    assert waiting.mail(now=WEDNESDAY) is True
    assert "1 publisher asks to be verified." in _emails("waiting")[0].body


def test_the_operations_check_sends_it(world, monkeypatch):
    from omega_hub import temporal

    monkeypatch.setattr(ops, "check_and_page", lambda: {"paged": 0})
    monkeypatch.setattr(waiting, "mail", lambda: True)
    check = getattr(temporal.check_operations, "__wrapped__", temporal.check_operations)
    assert check() == {"paged": 0, "unroutedReplayed": 0, "waitingMailed": True}


def test_support_hours_end_at_the_closing_time():
    calendar = support_hours.DEFAULT
    assert support_hours.is_open(WEDNESDAY.replace(hour=9), calendar)
    assert not support_hours.is_open(WEDNESDAY.replace(hour=17), calendar)
    assert not support_hours.is_open(WEDNESDAY + timedelta(days=3), calendar)


# Turning a verification request down -----------------------------------------------------------------


def test_a_verification_request_can_be_turned_down(world):
    Publisher.objects.filter(handle="c-test").update(
        verification_request="See my site."
    )
    path = "/omega-hub/v1/review/publishers"
    assert len(world.b.get(f"{path}?verification=requested").json()) == 1
    answer = world.b.post(
        f"{path}/c-test/unverify",
        {"note": "The page does not name this handle."},
        format="json",
    )
    assert answer.status_code == 200, answer.content
    assert answer.json()["tier"] == "community"
    assert answer.json()["verificationRequested"] is False
    assert world.b.get(f"{path}?verification=requested").json() == []
    (email,) = _emails("moderation")
    assert "verification request declined" in email.subject
    assert "does not name this handle" in email.body
    assert AuditEvent.objects.filter(action="publisher.verification_declined").exists()

    # Taking a badge away still says so.
    Publisher.objects.filter(handle="c-test").update(tier="verified")
    world.b.post(f"{path}/c-test/unverify", {"note": "It lapsed."}, format="json")
    assert "verification removed" in _emails("moderation")[-1].subject
