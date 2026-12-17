"""TH-15429: gateway webhooks and email alerts filter by API key, request
metadata and status class, and their payloads say whose request it was."""

from unittest.mock import patch

import pytest

from agentcc.services.notification_filters import (
    FilterError,
    matches,
    normalize_filters,
    route_fields,
    status_class,
)
from agentcc.services.outbound_settings import alerting_settings_error

# --- the filter itself (no database) ----------------------------------------


def test_normalize_trims_dedupes_and_drops_empty_parts():
    assert normalize_filters(None) == {}
    assert normalize_filters({}) == {}
    assert normalize_filters(
        {
            "api_keys": [" checkout-prod ", "checkout-prod"],
            "metadata": {"application": ["checkout"], "service": []},
            "status_classes": [],
        }
    ) == {"api_keys": ["checkout-prod"], "metadata": {"application": ["checkout"]}}


@pytest.mark.parametrize(
    "value, message",
    [
        ([], "must be a JSON object"),
        ({"keys": ["a"]}, "unknown fields: keys"),
        ({"api_keys": "a"}, "list of strings"),
        ({"api_keys": [""]}, "empty value"),
        ({"metadata": {"": ["a"]}}, "metadata keys"),
        ({"metadata": {"application": "checkout"}}, "list of strings"),
        ({"status_classes": ["3xx"]}, "'3xx'"),
        ({"api_keys": ["x"] * 51}, "at most 50"),
    ],
)
def test_normalize_refuses_bad_filters(value, message):
    with pytest.raises(FilterError, match=message):
        normalize_filters(value)


@pytest.mark.parametrize(
    "entry, expected",
    [
        ({"status_code": 200}, ""),
        ({"status_code": 499, "is_error": True}, ""),
        ({"status_code": 403, "error_source": "gateway"}, "4xx"),
        ({"status_code": 429}, "4xx"),
        ({"status_code": 500}, "5xx"),
        ({"status_code": 0, "is_error": True}, "5xx"),
        ({"status_code": 400, "error_source": "provider"}, "provider"),
        ({"status_code": 502, "error_category": "provider"}, "provider"),
    ],
)
def test_status_class(entry, expected):
    assert status_class(entry) == expected


CHECKOUT_5XX = {
    "status_code": 500,
    "metadata": {"application": "checkout", "service": "cart", "featureId": "f-9"},
}
CHECKOUT_KEY = ("key_abc", "6f0c0e4e-0000-4000-8000-000000000001", "checkout-prod")


@pytest.mark.parametrize(
    "filters, event, expected",
    [
        ({}, "error.occurred", True),
        ({"api_keys": ["checkout-prod"]}, "error.occurred", True),
        ({"api_keys": ["key_abc"]}, "error.occurred", True),
        ({"api_keys": ["billing-prod"]}, "error.occurred", False),
        ({"metadata": {"application": ["checkout", "search"]}}, "error.occurred", True),
        ({"metadata": {"application": ["search"]}}, "error.occurred", False),
        (
            {"metadata": {"featureId": ["f-9"], "service": ["cart"]}},
            "error.occurred",
            True,
        ),
        ({"metadata": {"team": ["payments"]}}, "error.occurred", False),
        ({"status_classes": ["5xx"]}, "error.occurred", True),
        ({"status_classes": ["4xx", "provider"]}, "error.occurred", False),
        # The status class narrows error.occurred only.
        ({"status_classes": ["4xx"]}, "request.completed", True),
    ],
)
def test_matches(filters, event, expected):
    assert matches(filters, CHECKOUT_5XX, event, CHECKOUT_KEY) is expected


def test_route_fields_name_the_key_application_service_and_filtered_metadata():
    fields = route_fields(
        CHECKOUT_5XX,
        {"metadata": {"featureId": ["f-9"]}},
        "key_abc",
        "checkout-prod",
    )
    assert fields == {
        "api_key_id": "key_abc",
        "api_key_name": "checkout-prod",
        "application": "checkout",
        "service": "cart",
        "status_class": "5xx",
        "error_code": "",
        "metadata": {"featureId": "f-9", "application": "checkout", "service": "cart"},
    }


def test_alerting_settings_refuse_a_bad_rule_filter():
    ok = {"rules": [{"name": "r", "filters": {"status_classes": ["5xx"]}}]}
    assert alerting_settings_error(ok) is None
    bad = {"rules": {"r": {"filters": {"status_classes": ["3xx"]}}}}
    assert "alerting.rules.r.filters.status_classes" in alerting_settings_error(bad)
    # A rule stored turned off is not checked.
    off = {"rules": [{"name": "r", "enabled": False, "filters": {"x": 1}}]}
    assert alerting_settings_error(off) is None


# --- dispatch (database) -----------------------------------------------------


@pytest.fixture
def keys(organization):
    from agentcc.models import AgentccAPIKey

    return {
        name: AgentccAPIKey.objects.create(
            organization=organization, gateway_key_id=f"gw-{name}", name=name
        )
        for name in ("checkout-prod", "billing-prod")
    }


def _webhook(organization, name, events, filters):
    from agentcc.models.webhook import AgentccWebhook

    return AgentccWebhook.no_workspace_objects.create(
        organization=organization,
        name=name,
        url=f"https://hooks.example.invalid/{name}",
        events=events,
        filters=filters,
        is_active=True,
    )


def _entry(organization, request_id, key, status_code=200, metadata=None, **extra):
    return {
        "request_id": request_id,
        "model": "gpt-5.5",
        "auth_key_id": f"gw-{key}",
        "status_code": status_code,
        "metadata": {"org_id": str(organization.id), **(metadata or {})},
        **extra,
    }


@pytest.mark.django_db
def test_each_webhook_gets_only_the_events_its_filters_route_to_it(organization, keys):
    from agentcc.models.webhook import AgentccWebhookEvent
    from agentcc.services.log_ingestion import _dispatch_webhook_events

    checkout = _webhook(
        organization,
        "checkout-team",
        ["error.occurred"],
        {"metadata": {"application": ["checkout"]}, "status_classes": ["5xx"]},
    )
    billing = _webhook(
        organization,
        "billing-team",
        ["error.occurred"],
        {"api_keys": ["billing-prod"], "status_classes": ["4xx"]},
    )
    everyone = _webhook(organization, "everyone", ["error.occurred"], {})
    logs = [
        _entry(
            organization,
            "checkout-500",
            "checkout-prod",
            500,
            {"application": "checkout", "service": "cart"},
        ),
        _entry(
            organization,
            "checkout-403",
            "checkout-prod",
            403,
            {"application": "checkout"},
        ),
        _entry(
            organization,
            "checkout-provider",
            "checkout-prod",
            502,
            {"application": "checkout"},
            error_source="provider",
        ),
        _entry(organization, "billing-403", "billing-prod", 403),
        _entry(organization, "billing-500", "billing-prod", 500),
    ]
    with patch("agentcc.services.webhook_delivery.deliver_webhook_events"):
        _dispatch_webhook_events(organization, logs)

    def received(webhook):
        return sorted(
            e.payload["request_id"]
            for e in AgentccWebhookEvent.no_workspace_objects.filter(webhook=webhook)
        )

    assert received(checkout) == ["checkout-500"]
    assert received(billing) == ["billing-403"]
    assert received(everyone) == sorted(entry["request_id"] for entry in logs)

    payload = AgentccWebhookEvent.no_workspace_objects.get(webhook=checkout).payload
    assert payload["api_key_id"] == "gw-checkout-prod"
    assert payload["api_key_name"] == "checkout-prod"
    assert payload["application"] == "checkout"
    assert payload["service"] == "cart"
    assert payload["status_class"] == "5xx"
    assert payload["event"] == "error.occurred"


@pytest.mark.django_db
def test_email_alert_fires_only_for_a_matching_request(organization, keys):
    from agentcc.models import AgentccEmailAlert
    from agentcc.services.log_ingestion import _send_email_alerts

    alert = AgentccEmailAlert.objects.create(
        organization=organization,
        name="checkout-oncall",
        recipients=["checkout@example.com"],
        events=["error.occurred"],
        provider="sendgrid",
        filters={"api_keys": ["checkout-prod"], "status_classes": ["5xx"]},
    )
    start = "agentcc.services.email_sender.send_alert_email_activity.apply_async"
    with patch(start) as send:
        _send_email_alerts(
            organization,
            [
                _entry(organization, "billing-500", "billing-prod", 500),
                _entry(organization, "checkout-403", "checkout-prod", 403),
            ],
        )
        assert send.call_count == 0
        alert.refresh_from_db()
        assert alert.last_triggered_at is None

        _send_email_alerts(
            organization,
            [
                _entry(
                    organization,
                    "checkout-500",
                    "checkout-prod",
                    500,
                    {"application": "checkout"},
                )
            ],
        )
        assert send.call_count == 1
        alert_id, event_type, context = send.call_args.kwargs["args"]
        assert (alert_id, event_type) == (str(alert.id), "error.occurred")
        assert context["request_id"] == "checkout-500"
        assert context["api_key_name"] == "checkout-prod"
        assert context["application"] == "checkout"
        assert context["status_class"] == "5xx"


@pytest.mark.django_db
def test_webhook_api_saves_normalized_filters_and_refuses_bad_ones(auth_client, user):
    from agentcc.models.webhook import AgentccWebhook

    webhook = AgentccWebhook.objects.create(
        organization=user.organization,
        name="checkout-team",
        url="https://example.com/webhook",
        events=["error.occurred"],
    )
    url = f"/agentcc/webhooks/{webhook.id}/"

    response = auth_client.patch(
        url,
        {
            "filters": {
                "metadata": {"application": [" checkout "]},
                "status_classes": ["5xx"],
                "api_keys": [],
            }
        },
        format="json",
    )
    assert response.status_code == 200, response.json()
    webhook.refresh_from_db()
    assert webhook.filters == {
        "metadata": {"application": ["checkout"]},
        "status_classes": ["5xx"],
    }

    response = auth_client.patch(
        url, {"filters": {"status_classes": ["3xx"]}}, format="json"
    )
    assert response.status_code == 400
    webhook.refresh_from_db()
    assert webhook.filters["status_classes"] == ["5xx"]


@pytest.mark.django_db
def test_email_alert_api_saves_filters(auth_client, user):
    from agentcc.models import AgentccEmailAlert

    alert = AgentccEmailAlert.objects.create(
        organization=user.organization,
        name="checkout-oncall",
        recipients=["checkout@example.com"],
        events=["error.occurred"],
        provider="sendgrid",
    )
    response = auth_client.patch(
        f"/agentcc/email-alerts/{alert.id}/",
        {"filters": {"api_keys": ["checkout-prod"]}},
        format="json",
    )
    assert response.status_code == 200, response.json()
    alert.refresh_from_db()
    assert alert.filters == {"api_keys": ["checkout-prod"]}
    listed = auth_client.get("/agentcc/email-alerts/").json()["result"]
    assert listed[0]["filters"] == {"api_keys": ["checkout-prod"]}
