"""Tests for budget.warning webhook and email alert threshold delivery."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest

from agentcc.models import AgentccEmailAlert, AgentccWebhook, AgentccWebhookEvent
from agentcc.serializers.email_alert import AgentccEmailAlertWriteSerializer
from agentcc.serializers.webhook import AgentccWebhookSerializer
from agentcc.services import alert_dispatcher, email_sender, log_ingestion

pytestmark = pytest.mark.django_db

# Use current-month timestamps so keys remain active under timezone.now().
NOW = datetime.now(UTC).replace(microsecond=0)
MONTH = NOW.replace(day=1, hour=0, minute=0, second=0)
NEXT_MONTH = (MONTH + timedelta(days=32)).replace(day=1)


def _utc_z(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _warning_entry(
    request_id: str,
    *,
    warnings: list[dict] | None = None,
    timestamp: str | None = None,
) -> dict:
    metadata = {}
    if warnings is not None:
        metadata["budget_warnings"] = json.dumps(warnings)
    return {
        "request_id": request_id,
        "model": "gpt-4o",
        "provider": "openai",
        "status_code": 200,
        "is_error": False,
        "timestamp": timestamp or _utc_z(NOW),
        "metadata": metadata,
    }


def _make_warning(
    *,
    level: str = "key:ci",
    period: str = "monthly",
    period_start: str | None = None,
    threshold: float = 0.85,
    spend: float = 85.0,
    limit: float = 100.0,
) -> dict:
    return {
        "level": level,
        "period": period,
        "period_start": period_start or _utc_z(MONTH),
        "threshold": threshold,
        "spend": spend,
        "limit": limit,
    }


def test_serializers_accept_budget_warning_event():
    email_ser = AgentccEmailAlertWriteSerializer(
        data={
            "name": "Budget Warn Email",
            "recipients": ["ops@example.com"],
            "events": ["budget.warning"],
            "provider": "sendgrid",
            "provider_config": {"api_key": "SG.test", "from_email": "a@example.com"},
        }
    )
    assert email_ser.is_valid(), email_ser.errors

    with patch("agentcc.serializers.webhook.ensure_public_http_url"):
        webhook_ser = AgentccWebhookSerializer(
            data={
                "name": "budget-warn-webhook",
                "url": "https://hooks.example.com/budget",
                "events": ["budget.warning"],
            }
        )
        assert webhook_ser.is_valid(), webhook_ser.errors


def test_budget_warning_dedupes_per_threshold_and_rearms_on_new_period(organization):
    webhook = AgentccWebhook.objects.create(
        organization=organization,
        name="budget-warnings-hook",
        url="https://hooks.example.com/budget-warn",
        events=["budget.warning"],
        is_active=True,
    )
    AgentccEmailAlert.objects.create(
        organization=organization,
        name="Budget Warnings Email",
        recipients=["ops@example.com"],
        events=["budget.warning"],
        provider="sendgrid",
        cooldown_minutes=0,
        is_active=True,
    )

    with patch.object(
        email_sender, "deliver_email", return_value={"success": True}
    ) as deliver_mock:
        # 1. Request below threshold (no warning metadata) -> 0 webhooks, 0 emails.
        below = [_warning_entry("req-below")]
        log_ingestion._dispatch_webhook_events(organization, below)
        log_ingestion._send_email_alerts(organization, below)
        alert_dispatcher.dispatch_pending(organization.id)
        assert AgentccWebhookEvent.objects.filter(webhook=webhook).count() == 0
        assert deliver_mock.call_count == 0

        # 2. First crossing of 85% -> 1 webhook + 1 email.
        w85 = _make_warning(threshold=0.85, spend=85.0)
        at85 = [_warning_entry("req-85-a", warnings=[w85])]
        log_ingestion._dispatch_webhook_events(organization, at85)
        log_ingestion._send_email_alerts(organization, at85)
        alert_dispatcher.dispatch_pending(organization.id)

        events = list(
            AgentccWebhookEvent.objects.filter(webhook=webhook).order_by("created_at")
        )
        assert len(events) == 1
        assert events[0].event_type == "budget.warning"
        assert events[0].payload["budget_level"] == "key:ci"
        assert events[0].payload["threshold"] == 0.85
        assert events[0].payload["threshold_percent"] == 85.0
        assert deliver_mock.call_count == 1
        assert "85%" in deliver_mock.call_args.args[3]

        # 3. Repeat request above 85% in the same period -> 0 new webhooks, 0 emails.
        repeat85 = [_warning_entry("req-85-b", warnings=[w85])]
        log_ingestion._dispatch_webhook_events(organization, repeat85)
        log_ingestion._send_email_alerts(organization, repeat85)
        alert_dispatcher.dispatch_pending(organization.id)
        assert AgentccWebhookEvent.objects.filter(webhook=webhook).count() == 1
        assert deliver_mock.call_count == 1

        # 4. Crossing 95% in the same period -> 1 more webhook + 1 more email.
        w95 = _make_warning(threshold=0.95, spend=96.0)
        at95 = [_warning_entry("req-95", warnings=[w95])]
        log_ingestion._dispatch_webhook_events(organization, at95)
        log_ingestion._send_email_alerts(organization, at95)
        alert_dispatcher.dispatch_pending(organization.id)
        assert AgentccWebhookEvent.objects.filter(webhook=webhook).count() == 2
        assert deliver_mock.call_count == 2
        assert "95%" in deliver_mock.call_args.args[3]

        # 5. New period re-arms 85% -> 1 more webhook + 1 more email.
        w85_next = _make_warning(
            period_start=_utc_z(NEXT_MONTH),
            threshold=0.85,
            spend=86.0,
        )
        next_period = [
            _warning_entry(
                "req-next-85",
                warnings=[w85_next],
                timestamp=_utc_z(NEXT_MONTH + timedelta(days=1)),
            )
        ]
        log_ingestion._dispatch_webhook_events(organization, next_period)
        log_ingestion._send_email_alerts(organization, next_period)
        alert_dispatcher.dispatch_pending(organization.id)
        assert AgentccWebhookEvent.objects.filter(webhook=webhook).count() == 3
        assert deliver_mock.call_count == 3
