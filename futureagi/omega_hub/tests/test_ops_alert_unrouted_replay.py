from datetime import timedelta

import pytest
from django.core.cache import cache
from django.core.management import call_command
from django.utils import timezone

from omega_hub import conf, temporal
from omega_hub.models import EmailOutbox, EmailOutboxStatus
from omega_hub.services import notify, ops, waiting

pytestmark = pytest.mark.django_db


def test_two_retained_alerts_replay_without_duplicate_rows(
    monkeypatch, django_capture_on_commit_callbacks
):
    cache.clear()
    alerts = [
        {"id": "checker_stalled", "message": "old checker payload"},
        {"id": "storage_unprovisioned", "message": "storage unavailable"},
    ]
    monkeypatch.setattr(notify, "ops_recipients", lambda: [])
    assert [notify.ops_alert(alert) for alert in alerts] == [False, False]
    assert EmailOutbox.objects.filter(template="ops_alert").count() == 2

    dispatched = []
    monkeypatch.setattr(notify, "ops_recipients", lambda: ["ops@example.com"])
    monkeypatch.setattr(notify.outbox, "dispatch", dispatched.append)
    current_alerts = [
        {"id": "checker_stalled", "message": "current checker payload"},
        {"id": "storage_unprovisioned", "message": "current storage payload"},
    ]
    with django_capture_on_commit_callbacks(execute=True):
        assert [notify.ops_alert(alert) for alert in current_alerts] == [True, True]

    rows = list(EmailOutbox.objects.filter(template="ops_alert").order_by("created_at"))
    assert len(rows) == 2
    assert [row.status for row in rows] == [EmailOutboxStatus.PENDING] * 2
    assert [row.recipients for row in rows] == [["ops@example.com"]] * 2
    assert "current checker payload" in rows[0].body
    assert "current storage payload" in rows[1].body
    assert dispatched == [str(row.pk) for row in rows]
    assert notify.replay_unrouted_ops_alerts() == 0


def test_cleared_alert_replays_on_next_operations_check(
    monkeypatch, django_capture_on_commit_callbacks
):
    cache.clear()
    alert = {"id": "checker_stalled", "message": "checker cleared later"}
    monkeypatch.setattr(notify, "ops_recipients", lambda: [])
    assert notify.ops_alert(alert) is False
    row = EmailOutbox.objects.get(template="ops_alert")

    dispatched = []
    monkeypatch.setattr(notify, "ops_recipients", lambda: ["ops@example.com"])
    monkeypatch.setattr(notify.outbox, "dispatch", dispatched.append)
    monkeypatch.setattr(conf, "profile_enabled", lambda: True)
    monkeypatch.setattr(ops, "check_and_page", lambda: {"alerts": [], "paged": 0})
    monkeypatch.setattr(waiting, "mail", lambda: False)
    with django_capture_on_commit_callbacks(execute=True):
        result = temporal.check_operations._original_func()

    row.refresh_from_db()
    assert result["unroutedReplayed"] == 1
    assert row.status == EmailOutboxStatus.PENDING
    assert row.recipients == ["ops@example.com"]
    assert dispatched == [str(row.pk)]
    assert notify.replay_unrouted_ops_alerts() == 0


def test_ops_alert_prefers_retained_row_and_refreshes_created_at(
    monkeypatch, django_capture_on_commit_callbacks
):
    old_routed = EmailOutbox.objects.create(
        template="ops_alert",
        recipients=["old@example.com"],
        subject="Omega Hub alert: checker_stalled",
        body="old",
        status=EmailOutboxStatus.DEAD,
    )
    retained = EmailOutbox.objects.create(
        template="ops_alert",
        recipients=[],
        subject="Omega Hub alert: checker_stalled",
        body="retained",
        status=EmailOutboxStatus.DEAD,
    )
    old_created_at = timezone.now() - timedelta(hours=2)
    EmailOutbox.objects.filter(pk=old_routed.pk).update(created_at=old_created_at)
    EmailOutbox.objects.filter(pk=retained.pk).update(
        created_at=old_created_at + timedelta(minutes=1)
    )
    dispatched = []
    monkeypatch.setattr(notify, "ops_recipients", lambda: ["ops@example.com"])
    monkeypatch.setattr(notify.outbox, "dispatch", dispatched.append)

    with django_capture_on_commit_callbacks(execute=True):
        assert (
            notify.ops_alert({"id": "checker_stalled", "message": "refreshed"}) is True
        )

    retained.refresh_from_db()
    old_routed.refresh_from_db()
    assert retained.recipients == ["ops@example.com"]
    assert retained.body.startswith("refreshed")
    assert retained.created_at > old_created_at
    assert old_routed.recipients == ["old@example.com"]
    assert dispatched == [str(retained.pk)]


def test_empty_recipient_operator_replay_keeps_row_dead(monkeypatch):
    row = EmailOutbox.objects.create(
        template="ops_alert",
        recipients=[],
        subject="Omega Hub alert: checker_stalled",
        body="retained",
        status=EmailOutboxStatus.DEAD,
    )
    monkeypatch.setattr(notify, "ops_recipients", lambda: [])
    call_command("omega_hub_outbox", all_dead=True)
    row.refresh_from_db()
    assert row.status == EmailOutboxStatus.DEAD
    assert row.recipients == []


def test_retention_failure_does_not_abort_alert(monkeypatch):
    cache.clear()
    monkeypatch.setattr(notify, "ops_recipients", lambda: [])

    def fail_retention(_alert):
        raise RuntimeError("retention unavailable")

    monkeypatch.setattr(notify, "_retain_unrouted_alert", fail_retention)
    assert notify.ops_alert({"id": "checker_stalled", "message": "warning"}) is False
