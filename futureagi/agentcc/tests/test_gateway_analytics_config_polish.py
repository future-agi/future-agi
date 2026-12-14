from datetime import timedelta
from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest
from django.utils import timezone

from agentcc.models import AgentccOrgConfig, AgentccRequestLog
from agentcc.services.analytics import get_error_breakdown, get_overview_kpis
from agentcc.services.log_ingestion import _event_types, _is_request_error


def test_499_client_cancel_is_not_treated_as_error_in_log_ingestion():
    cancelled = {
        "status_code": 499,
        "is_error": True,
        "error_message": "client cancelled",
    }
    assert _is_request_error(cancelled) is False
    assert "error.occurred" not in _event_types(cancelled)

    real_err = {"status_code": 502, "is_error": False, "error_message": "bad gateway"}
    assert _is_request_error(real_err) is True
    assert "error.occurred" in _event_types(real_err)


@pytest.mark.django_db
def test_499_client_cancel_excluded_from_analytics_error_rate(organization):
    now = timezone.now()
    AgentccRequestLog.no_workspace_objects.create(
        organization=organization,
        request_id="req-ok-1",
        model="gpt-5-mini",
        provider="openai",
        status_code=200,
        is_error=False,
        latency_ms=100,
        cost=Decimal("0.001"),
        started_at=now - timedelta(minutes=5),
    )
    AgentccRequestLog.no_workspace_objects.create(
        organization=organization,
        request_id="req-cancel-499",
        model="gpt-5-mini",
        provider="openai",
        status_code=499,
        is_error=True,
        error_message="client cancelled",
        latency_ms=50,
        cost=Decimal("0"),
        started_at=now - timedelta(minutes=4),
    )
    AgentccRequestLog.no_workspace_objects.create(
        organization=organization,
        request_id="req-err-500",
        model="gpt-5-mini",
        provider="openai",
        status_code=500,
        is_error=True,
        error_message="upstream 500",
        latency_ms=200,
        cost=Decimal("0"),
        started_at=now - timedelta(minutes=3),
    )

    qs = AgentccRequestLog.no_workspace_objects.filter(organization=organization)
    kpis = get_overview_kpis(qs, now - timedelta(hours=1), now + timedelta(minutes=1))
    assert kpis["total_requests"]["value"] == 3
    assert kpis["error_rate"]["value"] == 33.33

    breakdown = get_error_breakdown(
        qs, now - timedelta(hours=1), now + timedelta(minutes=1)
    )
    assert breakdown["total_errors"] == 1
    assert breakdown["total_requests"] == 3


@pytest.mark.django_db
def test_gateway_config_surfaces_operator_guardrails(auth_client):
    fake_client = MagicMock()
    fake_client.health_check.return_value = {"status": "ok"}
    fake_client.get_config.return_value = {
        "guardrails": {
            "enabled": True,
            "checks": [
                {
                    "name": "pii-detection",
                    "stage": "pre",
                    "action": "block",
                    "enabled": True,
                },
            ],
        }
    }

    with patch("agentcc.views.gateway.get_gateway_client", return_value=fake_client):
        resp = auth_client.get("/agentcc/gateways/default/config/")

    assert resp.status_code == 200
    payload = resp.json()["result"]
    assert payload["gateway"]["status"] == "healthy"
    assert payload["gateway"]["operator_guardrails"] == [
        {"name": "pii-detection", "stage": "pre", "action": "block", "enabled": True}
    ]


@pytest.mark.django_db
def test_org_config_save_records_change_description(auth_client, organization):
    with patch(
        "agentcc.views.org_config.push_active_org_config", return_value=(True, None)
    ):
        resp = auth_client.post(
            "/agentcc/org-configs/",
            {
                "model_map": {"fast": "openai"},
                "change_description": "Route fast alias to OpenAI",
            },
            format="json",
        )
    assert resp.status_code in (200, 201), resp.content
    stored = (
        AgentccOrgConfig.no_workspace_objects.filter(
            organization=organization, is_active=True
        )
        .order_by("-version")
        .first()
    )
    assert stored is not None
    assert stored.change_description == "Route fast alias to OpenAI"
