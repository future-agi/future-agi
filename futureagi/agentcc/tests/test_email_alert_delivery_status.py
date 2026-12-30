"""TH-15427: an event email alert shows why it was not sent, and the Email
Alerts list says when no Temporal worker is there to send it."""

from datetime import timedelta
from email import message_from_string
from email.utils import parsedate_to_datetime
from unittest.mock import AsyncMock, patch

import pytest
from django.core.cache import cache
from django.utils import timezone

from agentcc.models import AgentccAPIKey, AgentccEmailAlert
from agentcc.services import alert_dispatcher, email_sender
from agentcc.services.email_sender import (
    ALERT_EMAIL_QUEUE,
    WORKER_STATUS_CACHE_KEY,
    alert_email_worker_available,
    safe_delivery_error,
    send_alert_email_activity,
)
from agentcc.services.log_ingestion import ingest_request_logs

pytestmark = [pytest.mark.django_db, pytest.mark.integration]

ALERTS_URL = "/agentcc/email-alerts/"
START = "tfc.temporal.drop_in.runner.start_activity"
SECRET = "SG.SyntheticSecretKey1234567890"


@pytest.fixture(autouse=True)
def _no_webhooks():
    with patch("agentcc.services.webhook_delivery.deliver_webhook_events"):
        yield


@pytest.fixture
def alert(organization):
    AgentccAPIKey.objects.create(
        gateway_key_id="key-email-delivery-status",
        name="email-delivery-status-key",
        organization=organization,
    )
    return AgentccEmailAlert.objects.create(
        organization=organization,
        name="errors-delivery-status",
        recipients=["ops@example.com"],
        events=["error.occurred"],
        provider="sendgrid",
        cooldown_minutes=5,
    )


def test_a_provider_status_is_shown_and_its_answer_is_not():
    refused = f'SendGrid error (HTTP 401): {{"errors":"bad key {SECRET}"}}'
    assert email_sender.public_error(refused) == "SendGrid error (HTTP 401)."
    assert email_sender.public_error(f"bad key {SECRET}") == email_sender.SEND_FAILED


def test_the_mails_name_the_product(alert, monkeypatch):
    mails = []

    def send(config, recipients, subject, body):
        mails.append((subject, body))
        return {"success": True}

    monkeypatch.setattr(email_sender, "_send_via_sendgrid", send)
    seen = {"count": 1, "context": {}}
    email_sender.send_alert_email(alert, "error.occurred", {})
    email_sender.send_alert_digest(alert, {"error.occurred": seen})
    email_sender.send_test_email(alert)
    assert len(mails) == 3
    for subject, body in mails:
        assert subject.startswith("[Future AGI] Alert: ")
        assert "Future AGI Gateway Alert" in body
        assert "agentcc" not in (subject + body).lower()


def test_an_smtp_mail_has_a_date_and_an_id(alert):
    config = {"host": "smtp.example.com", "from_email": "Ops <alerts@example.com>"}
    with (
        patch.object(
            email_sender,
            "resolve_public_smtp_target",
            return_value=("smtp.example.com", 587, ["192.0.2.1"]),
        ),
        patch.object(email_sender.smtplib, "SMTP") as smtp,
    ):
        result = email_sender._send_via_smtp(config, ["a@example.com"], "s", "<p>b</p>")
    assert result == {"success": True, "certificate_unverified": False}
    mail = message_from_string(smtp.return_value.sendmail.call_args.args[2])
    assert parsedate_to_datetime(mail["Date"]).tzinfo is not None
    assert mail["Message-ID"].endswith("@example.com>")


def _error_event(organization, request_id):
    return {
        "request_id": request_id,
        "model": "gpt-5.5",
        "auth_key_id": "key-email-delivery-status",
        "metadata": {"org_id": str(organization.id)},
        "status_code": 500,
        "error_message": "upstream failed",
    }


@pytest.fixture
def mails():
    """The (subject, body, recipients) of each email that went to the provider."""
    sent = []

    def send(config, recipients, subject, body):
        sent.append((subject, body, recipients))
        return {"success": True}

    with patch.object(email_sender, "_send_via_sendgrid", side_effect=send):
        yield sent


def _at_once(name, args, **kwargs):
    alert_dispatcher.dispatch_pending(org_id=args[0])


def _later(alert, minutes):
    """One tick of the every-minute schedule, that much later."""
    AgentccEmailAlert.no_workspace_objects.filter(id=alert.id).update(
        last_triggered_at=timezone.now() - timedelta(minutes=minutes)
    )
    alert_dispatcher.evaluate_email_alerts()


@pytest.mark.django_db(transaction=True)
def test_events_in_the_cooldown_go_out_together_in_the_next_email(
    organization, alert, mails
):
    """The first event is sent at once. Those that come while its cooldown runs, of
    another kind too, are one email when it is over."""
    alert.events = ["error.occurred", "guardrail.triggered"]
    alert.save(update_fields=["events"])
    with patch(START, side_effect=_at_once) as start:
        ingest_request_logs([_error_event(organization, "first")])
        assert len(mails) == 1 and "first" in mails[0][1]
        alert.refresh_from_db()
        assert alert.last_triggered_at is not None and alert.last_error in (None, "")

        ingest_request_logs(
            [
                _error_event(organization, "second"),
                {
                    **_error_event(organization, "blocked"),
                    "status_code": 403,
                    "guardrail_triggered": True,
                },
            ]
        )
        ingest_request_logs([_error_event(organization, "last")])
        assert len(mails) == 1
        assert start.call_count == 1  # nothing to start before the cooldown ends

        _later(alert, 4)
        assert len(mails) == 1
        _later(alert, 6)
    assert len(mails) == 2
    subject, body, _ = mails[1]
    assert "Error Occurred" in subject and "Guardrail Triggered" in subject
    assert "last" in body and "blocked" in body and "first" not in body
    alert.refresh_from_db()
    assert alert.dispatch_state["pending"] == {}


@pytest.mark.django_db(transaction=True)
def test_a_test_email_leaves_the_cooldown_alone(
    auth_client, organization, alert, mails
):
    """Two tests in a row are sent, and the first real event after them too."""
    for _ in range(2):
        response = auth_client.post(f"{ALERTS_URL}{alert.id}/test/", {}, format="json")
        assert response.status_code == 200, response.json()
    alert.refresh_from_db()
    assert len(mails) == 2 and alert.last_triggered_at is None
    with patch(START, side_effect=_at_once):
        ingest_request_logs([_error_event(organization, "real")])
    assert len(mails) == 3 and "real" in mails[2][1]
    # Nor does a cooldown that runs stop a test, here one to a single address.
    response = auth_client.post(
        f"{ALERTS_URL}{alert.id}/test/",
        {"recipient_override": "me@example.com"},
        format="json",
    )
    assert response.status_code == 200 and len(mails) == 4
    assert mails[2][2] == ["ops@example.com"] and mails[3][2] == ["me@example.com"]


@pytest.mark.django_db(transaction=True)
def test_an_alert_that_cannot_keep_its_event_does_not_stop_another(
    organization, alert, mails
):
    other = AgentccEmailAlert.objects.create(
        organization=organization,
        name="another",
        recipients=["other@example.com"],
        events=["error.occurred"],
        provider="sendgrid",
    )
    record, broken = alert_dispatcher._record, []

    def fail_once(alert_ids, events):
        if not broken:
            broken.extend(alert_ids)
            raise RuntimeError("no connection")
        return record(alert_ids, events)

    with (
        patch.object(alert_dispatcher, "_record", side_effect=fail_once),
        patch(START, side_effect=_at_once),
    ):
        ingest_request_logs([_error_event(organization, "for-both")])
    kept = ({alert.id, other.id} - set(broken)).pop()
    assert [mail[2] for mail in mails] == [
        AgentccEmailAlert.no_workspace_objects.get(id=kept).recipients
    ]


@pytest.mark.django_db(transaction=True)
def test_a_used_up_budget_is_one_email_for_its_period(organization, alert, mails):
    alert.events, alert.cooldown_minutes = ["budget.exceeded"], 0
    alert.save(update_fields=["events", "cooldown_minutes"])
    refused = {"status_code": 402, "error_code": "budget_exceeded"}
    with patch(START, side_effect=_at_once):
        for request in ("one", "two"):
            ingest_request_logs([{**_error_event(organization, request), **refused}])
    assert len(mails) == 1 and "one" in mails[0][1]


@pytest.mark.django_db(transaction=True)
def test_dispatch_failure_is_kept_on_the_alert_without_the_exception_text(
    organization, alert, mails
):
    """Temporal down: the failure shows on the alert, and the event waits."""
    with patch(START, side_effect=RuntimeError(f"connect failed key={SECRET}")):
        ingest_request_logs([_error_event(organization, "down-1")])

    alert.refresh_from_db()
    assert alert.last_triggered_at is None
    assert alert.last_error_at is not None
    assert "RuntimeError" in alert.last_error
    assert f"'{ALERT_EMAIL_QUEUE}' queue" in alert.last_error
    assert SECRET not in alert.last_error
    assert "connect failed" not in alert.last_error

    alert_dispatcher.evaluate_email_alerts()
    alert.refresh_from_db()
    assert len(mails) == 1 and "down-1" in mails[0][1] and not alert.last_error


def test_provider_failure_is_kept_and_a_sent_email_clears_it(alert):
    alert.last_triggered_at = timezone.now()
    alert.save(update_fields=["last_triggered_at"])
    refused = {
        "success": False,
        "error": f'SendGrid error (HTTP 401): {{"errors":"bad key {SECRET}"}}',
    }

    with patch.object(email_sender, "_send_via_sendgrid", return_value=refused):
        send_alert_email_activity._original_func(str(alert.id), "error.occurred", {})
    alert.refresh_from_db()
    assert alert.last_error == "SendGrid error (HTTP 401)."
    assert alert.last_error_at is not None

    with patch.object(
        email_sender, "_send_via_sendgrid", return_value={"success": True}
    ):
        send_alert_email_activity._original_func(str(alert.id), "error.occurred", {})
    alert.refresh_from_db()
    assert alert.last_error is None
    assert alert.last_error_at is None


@pytest.mark.parametrize(
    ("error", "kept"),
    [
        ("Resend error (HTTP 422): body with key", "Resend error (HTTP 422)."),
        ("No recipients configured.", "No recipients configured."),
        (None, email_sender.EMAIL_DELIVERY_ERROR),
        ("x" * 900, "x" * email_sender.MAX_DELIVERY_ERROR_LENGTH),
    ],
)
def test_safe_delivery_error(error, kept):
    assert safe_delivery_error(error) == kept


def test_list_shows_the_last_error_and_warns_without_a_worker(
    auth_client, alert, monkeypatch
):
    monkeypatch.setattr(
        "agentcc.views.email_alert.alert_email_worker_available", lambda: False
    )
    AgentccEmailAlert.no_workspace_objects.filter(id=alert.id).update(
        last_error="SendGrid error (HTTP 401).",
        last_error_at=timezone.now() - timedelta(minutes=1),
    )

    response = auth_client.get(ALERTS_URL)

    assert response.status_code == 200, response.json()
    (row,) = response.json()["result"]
    assert row["last_error"] == "SendGrid error (HTTP 401)."
    assert row["last_error_at"]
    assert row["delivery_worker_available"] is False


def test_list_does_not_ask_temporal_when_no_alert_is_active(
    auth_client, alert, monkeypatch
):
    def _must_not_be_called():
        raise AssertionError("worker status asked with no active alert")

    monkeypatch.setattr(
        "agentcc.views.email_alert.alert_email_worker_available", _must_not_be_called
    )
    AgentccEmailAlert.no_workspace_objects.filter(id=alert.id).update(is_active=False)

    response = auth_client.get(ALERTS_URL)

    assert response.status_code == 200, response.json()
    assert response.json()["result"][0]["delivery_worker_available"] is None


@pytest.mark.parametrize(
    ("poller", "available"),
    [
        (AsyncMock(return_value=True), True),
        (AsyncMock(return_value=False), False),
        (AsyncMock(side_effect=ConnectionError("no temporal")), False),
    ],
)
def test_worker_status_reads_the_alert_email_queue_pollers(poller, available):
    cache.delete(WORKER_STATUS_CACHE_KEY)
    try:
        with (
            patch("tfc.temporal.common.client.get_client", AsyncMock()),
            patch("tfc.temporal.health.a_queue_has_live_poller", poller),
        ):
            assert alert_email_worker_available() is available
            # Cached: a second list does not ask Temporal again.
            assert alert_email_worker_available() is available
        assert poller.await_count == 1
        assert poller.await_args.args[1] == ALERT_EMAIL_QUEUE
    finally:
        cache.delete(WORKER_STATUS_CACHE_KEY)
