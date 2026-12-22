"""Regression tests for gateway webhook status codes, secret lookup, and error redaction."""

from unittest.mock import patch

import pytest
from rest_framework import status

WEBHOOK_ENDPOINTS = [
    (
        "/agentcc/webhook/logs/",
        {"logs": [{"request_id": "wh-err-1"}]},
        "agentcc.views.webhook.ingest_request_logs",
        "Failed to ingest request logs",
    ),
    (
        "/agentcc/webhook/shadow-results/",
        {"results": [{"request_id": "sh-err-1"}]},
        "agentcc.views.shadow_webhook.ShadowResultsWebhookView._ingest_shadow_results",
        "Failed to ingest shadow results",
    ),
]


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("path", "payload", "ingest_target", "expected_error"), WEBHOOK_ENDPOINTS
)
def test_webhook_returns_503_when_secret_unconfigured(
    api_client, monkeypatch, path, payload, ingest_target, expected_error
):
    monkeypatch.delenv("AGENTCC_WEBHOOK_SECRET", raising=False)
    response = api_client.post(path, payload, format="json")
    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert "Webhook secret not configured" in response.content.decode()


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("path", "payload", "ingest_target", "expected_error"), WEBHOOK_ENDPOINTS
)
def test_webhook_reads_env_secret_dynamically_and_returns_401_on_mismatch(
    api_client, monkeypatch, path, payload, ingest_target, expected_error
):
    monkeypatch.setenv("AGENTCC_WEBHOOK_SECRET", "rotated-runtime-secret")

    missing = api_client.post(path, payload, format="json")
    assert missing.status_code == status.HTTP_401_UNAUTHORIZED
    assert "Invalid webhook secret" in missing.content.decode()

    wrong = api_client.post(
        path, payload, format="json", HTTP_X_WEBHOOK_SECRET="wrong-secret"
    )
    assert wrong.status_code == status.HTTP_401_UNAUTHORIZED
    assert "Invalid webhook secret" in wrong.content.decode()

    with patch(ingest_target, return_value=1):
        ok = api_client.post(
            path,
            payload,
            format="json",
            HTTP_X_WEBHOOK_SECRET="rotated-runtime-secret",
        )
    assert ok.status_code == status.HTTP_200_OK
    assert ok.json()["result"] == {"ingested": 1}


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("path", "payload", "ingest_target", "expected_error"), WEBHOOK_ENDPOINTS
)
def test_webhook_returns_500_with_generic_message_on_ingestion_failure(
    api_client, monkeypatch, path, payload, ingest_target, expected_error
):
    monkeypatch.setenv("AGENTCC_WEBHOOK_SECRET", "runtime-secret")
    raw_detail = "internal database connection failure detail"

    with patch(ingest_target, side_effect=RuntimeError(raw_detail)):
        response = api_client.post(
            path,
            payload,
            format="json",
            HTTP_X_WEBHOOK_SECRET="runtime-secret",
        )

    assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
    body_text = response.content.decode()
    assert expected_error in body_text
    assert raw_detail not in body_text
