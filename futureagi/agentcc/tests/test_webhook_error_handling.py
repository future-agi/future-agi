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
    ),
    (
        "/agentcc/webhook/shadow-results/",
        {"results": [{"request_id": "sh-err-1"}]},
        "agentcc.views.shadow_webhook.ShadowResultWebhookView._ingest_shadow_results",
        "Failed to ingest shadow results",
    ),
]


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("path", "payload", "ingest_target", "expected_error"), WEBHOOK_ENDPOINTS
)
def test_webhook_returns_500_with_generic_message_on_ingestion_failure(
    api_client, monkeypatch, path, payload, ingest_target, expected_error
):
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

    assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
    body_text = response.content.decode()
    assert expected_error in body_text
    assert raw_detail not in body_text
