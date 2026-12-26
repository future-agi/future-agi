"""TH-15427: an event email alert shows why it was not sent, and the Email
Alerts list says when no Temporal worker is there to send it."""

from datetime import timedelta
from unittest.mock import AsyncMock, patch

import pytest
from django.core.cache import cache
from django.utils import timezone

from agentcc.models import AgentccAPIKey, AgentccEmailAlert
from agentcc.services import email_sender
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
START = "agentcc.services.email_sender.send_alert_email_activity.apply_async"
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


def _error_event(organization, request_id):
    return {
        "request_id": request_id,
        "model": "gpt-5.5",
        "auth_key_id": "key-email-delivery-status",
        "metadata": {"org_id": str(organization.id)},
        "status_code": 500,
        "error_message": "upstream failed",
    }


def test_error_event_sends_one_email_and_starts_the_cooldown(organization, alert):
    """Temporal up: an error.occurred event queues exactly one send and stamps
    last_triggered_at; another event inside the cooldown queues none."""
    with patch(START) as start:
        ingest_request_logs([_error_event(organization, "up-1")])
        assert start.call_count == 1
        alert_id, event_type, context = start.call_args.kwargs["args"]
        assert (alert_id, event_type) == (str(alert.id), "error.occurred")
        assert context["request_id"] == "up-1"
        alert.refresh_from_db()
        assert alert.last_triggered_at is not None
        assert alert.last_error is None

        ingest_request_logs([_error_event(organization, "up-2")])
        assert start.call_count == 1


def test_dispatch_failure_is_kept_on_the_alert_without_the_exception_text(
    organization, alert
):
    """Temporal down: the failure shows on the alert and the cooldown is kept."""
    with patch(START, side_effect=RuntimeError(f"connect failed key={SECRET}")):
        ingest_request_logs([_error_event(organization, "down-1")])

    alert.refresh_from_db()
    assert alert.last_triggered_at is None
    assert alert.last_error_at is not None
    assert "RuntimeError" in alert.last_error
    assert f"'{ALERT_EMAIL_QUEUE}' queue" in alert.last_error
    assert SECRET not in alert.last_error
    assert "connect failed" not in alert.last_error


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
