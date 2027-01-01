"""Regression tests for gateway webhook 500 server status and raw error redaction."""

from unittest.mock import patch

import pytest
from django.test import override_settings
from rest_framework import status

WEBHOOK_ENDPOINTS = [
    (
        "/agentcc/webhook/logs/",
        {"logs": [{"request_id": "wh-err-1"}]},
        "agentcc.views.webhook.ingest_request_logs",
        "Failed to ingest request logs",
        "Invalid webhook payload",
    ),
    (
        "/agentcc/webhook/shadow-results/",
        {"results": [{"request_id": "sh-err-1"}]},
        "agentcc.views.shadow_webhook.ShadowResultWebhookView._ingest_shadow_results",
        "Failed to ingest shadow results",
        "Invalid shadow webhook payload",
    ),
]


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("path", "payload", "ingest_target", "expected_500", "expected_400"),
    WEBHOOK_ENDPOINTS,
)
def test_webhook_returns_500_with_generic_message_on_ingestion_failure(
    api_client, monkeypatch, path, payload, ingest_target, expected_500, expected_400
):
    del expected_400
    monkeypatch.setenv("AGENTCC_WEBHOOK_SECRET", "runtime-secret")
    raw_detail = "internal database connection failure detail"

    with (
        override_settings(AGENTCC_WEBHOOK_SECRET=None),
        patch(ingest_target, side_effect=RuntimeError(raw_detail)),
    ):
        response = api_client.post(
            path,
            payload,
            format="json",
            HTTP_X_WEBHOOK_SECRET="runtime-secret",
        )

    # The gateway takes a 503 to mean that the batch was not taken, so a failure
    # in the middle of an ingestion must stay a 500.
    assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
    assert response.json()["code"] == "server_error"
    body_text = response.content.decode()
    assert expected_500 in body_text
    assert raw_detail not in body_text


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("configured", "expected_status"),
    [
        ("runtime-secret", status.HTTP_401_UNAUTHORIZED),
        ("", status.HTTP_503_SERVICE_UNAVAILABLE),
    ],
)
@pytest.mark.parametrize(
    ("path", "payload", "ingest_target"),
    [endpoint[:3] for endpoint in WEBHOOK_ENDPOINTS],
)
def test_webhook_ingests_nothing_from_a_refused_request(
    api_client, path, payload, ingest_target, configured, expected_status
):
    with (
        override_settings(AGENTCC_WEBHOOK_SECRET=configured),
        patch(ingest_target) as ingest,
    ):
        response = api_client.post(
            path, payload, format="json", HTTP_X_WEBHOOK_SECRET="other-secret"
        )

    assert response.status_code == expected_status
    ingest.assert_not_called()


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("path", "payload", "ingest_target", "expected_500", "expected_400"),
    WEBHOOK_ENDPOINTS,
)
def test_webhook_returns_400_with_generic_message_on_value_error(
    api_client, monkeypatch, path, payload, ingest_target, expected_500, expected_400
):
    del expected_500
    monkeypatch.setenv("AGENTCC_WEBHOOK_SECRET", "runtime-secret")
    raw_detail = "internal authoring meter detail"

    with (
        override_settings(AGENTCC_WEBHOOK_SECRET=None),
        patch(ingest_target, side_effect=ValueError(raw_detail)),
    ):
        response = api_client.post(
            path,
            payload,
            format="json",
            HTTP_X_WEBHOOK_SECRET="runtime-secret",
        )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    body_text = response.content.decode()
    assert expected_400 in body_text
    assert raw_detail not in body_text
