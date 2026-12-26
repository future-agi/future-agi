"""What a webhook event keeps of a request once it is delivered.

An organization whose gateway log storage is off still gets its webhooks, with
the details of the request. Once delivered, its event keeps the type, the
request ID, the status and the times; one that could not be delivered can still
be sent again whole. With log storage on, and for events that are not about one
request, the payload stays as sent.
"""

import json
from unittest.mock import MagicMock, patch

import pytest

from agentcc.models.webhook import AgentccWebhook, AgentccWebhookEvent
from agentcc.services.webhook_delivery import deliver_webhook_events
from ee.usage.models.usage import PlanEntitlement

pytestmark = pytest.mark.integration

REQUEST_PAYLOAD = {
    "event": "request.completed",
    "request_id": "req-1",
    "model": "gpt-4o-mini",
    "total_tokens": 15,
    "api_key_name": "support-bot",
    "metadata": {"customer": "acme"},
}
KEPT = {"event": "request.completed", "request_id": "req-1"}


def _event(organization, mode_code, *, payload=REQUEST_PAYLOAD, active=True, **fields):
    PlanEntitlement.all_objects.update_or_create(
        organization=organization,
        feature="gateway_log_storage_mode",
        plan="custom",
        defaults={"value_int": mode_code, "value_bool": None, "deleted": False},
    )
    webhook = AgentccWebhook.objects.create(
        organization=organization,
        name="history",
        url="https://example.com/hook",
        events=["request.completed"],
        is_active=active,
    )
    return AgentccWebhookEvent.objects.create(
        organization=organization,
        webhook=webhook,
        event_type=payload["event"],
        payload=payload,
        status=AgentccWebhookEvent.PENDING,
        **fields,
    )


def _deliver(event, status_code=200):
    """Deliver ``event`` to a webhook that answers ``status_code``; what it got."""
    http = MagicMock()
    http.post.return_value = MagicMock(status_code=status_code)
    with patch(
        "agentcc.services.webhook_delivery.build_ssrf_safe_session", return_value=http
    ):
        deliver_webhook_events(event_ids=[event.id])
    event.refresh_from_db()
    call = http.post.call_args
    return json.loads(call.kwargs["data"]) if call else None


OFF, RAW = 0, 1


def test_a_delivered_event_keeps_no_request_details(organization):
    event = _event(organization, OFF)

    assert _deliver(event) == REQUEST_PAYLOAD

    assert event.status == AgentccWebhookEvent.DELIVERED
    assert event.payload == KEPT


def test_an_event_keeps_them_until_it_is_delivered(organization):
    event = _event(organization, OFF, max_attempts=1)

    assert _deliver(event, 500) == REQUEST_PAYLOAD
    assert event.status == AgentccWebhookEvent.DEAD_LETTER
    assert event.payload == REQUEST_PAYLOAD

    # Sent again from the console: the webhook gets the whole payload.
    event.status = AgentccWebhookEvent.PENDING
    event.save(update_fields=["status"])
    assert _deliver(event) == REQUEST_PAYLOAD
    assert event.status == AgentccWebhookEvent.DELIVERED
    assert event.payload == KEPT


def test_an_event_of_a_webhook_turned_off_can_still_be_sent(organization):
    event = _event(organization, OFF, active=False)

    assert _deliver(event) is None

    assert event.status == AgentccWebhookEvent.DEAD_LETTER
    assert event.payload == REQUEST_PAYLOAD


def test_with_log_storage_the_payload_stays(organization):
    event = _event(organization, RAW)

    assert _deliver(event) == REQUEST_PAYLOAD

    assert event.status == AgentccWebhookEvent.DELIVERED
    assert event.payload == REQUEST_PAYLOAD


def test_an_event_that_is_not_about_one_request_stays(organization):
    payload = {"event": "batch.completed", "batch_id": "b-1", "total": 3}
    event = _event(organization, OFF, payload=payload)

    assert _deliver(event) == payload

    assert event.status == AgentccWebhookEvent.DELIVERED
    assert event.payload == payload
