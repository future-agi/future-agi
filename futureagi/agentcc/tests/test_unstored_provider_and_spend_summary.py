"""Regression tests for unstored metric buckets in spend summary and provider 24h stats."""

from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.db.models import Sum
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from agentcc.models import (
    AgentccAPIKey,
    AgentccRequestLog,
    AgentccRequestMetricBucket,
)
from agentcc.views.gateway import (
    _metric_buckets_in_scope,
    _summarize_provider_stats,
)

ADMIN_TOKEN = "0123456789abcdef0123456789abcdef"


@pytest.fixture(autouse=True)
def set_agentcc_admin_token():
    with (
        patch("agentcc.permissions.AGENTCC_ADMIN_TOKEN", ADMIN_TOKEN),
        patch("agentcc.services.gateway_client.AGENTCC_ADMIN_TOKEN", ADMIN_TOKEN),
    ):
        yield


@pytest.fixture
def admin_client():
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {ADMIN_TOKEN}")
    return client


@pytest.mark.django_db
class TestSpendSummaryUnstoredBuckets:
    def test_counts_unstored_metric_buckets_when_logs_absent(
        self, admin_client, organization
    ):
        now = timezone.now()
        AgentccAPIKey.no_workspace_objects.create(
            organization=organization,
            gateway_key_id="gw-key-unstored",
            name="unstored-service",
        )
        AgentccRequestMetricBucket.no_workspace_objects.create(
            organization=organization,
            bucket_start=now - timedelta(minutes=5),
            api_key_id="gw-key-unstored",
            model="gpt-4o",
            provider="openai",
            request_count=4,
            cost=Decimal("2.500000"),
            latency_ms_sum=800,
        )

        resp = admin_client.get("/agentcc/spend-summary/?period=monthly")
        assert resp.status_code == status.HTTP_200_OK
        org_data = resp.json()["result"]["orgs"][str(organization.id)]
        assert org_data["total_spend"] == pytest.approx(2.5)
        assert org_data["per_key"]["unstored-service"] == pytest.approx(2.5)
        assert org_data["per_model"]["gpt-4o"] == pytest.approx(2.5)

    def test_combines_stored_logs_and_unstored_metric_buckets(
        self, admin_client, organization
    ):
        now = timezone.now()
        AgentccAPIKey.no_workspace_objects.create(
            organization=organization,
            gateway_key_id="gw-key-combo",
            name="combo-service",
        )
        AgentccRequestLog.no_workspace_objects.create(
            organization=organization,
            request_id="req-combo-1",
            model="gpt-4o",
            provider="openai",
            api_key_id="gw-key-combo",
            cost=Decimal("1.250000"),
            started_at=now - timedelta(minutes=10),
        )
        AgentccRequestMetricBucket.no_workspace_objects.create(
            organization=organization,
            bucket_start=now - timedelta(minutes=5),
            api_key_id="gw-key-combo",
            model="gpt-4o",
            provider="openai",
            request_count=2,
            cost=Decimal("0.750000"),
            latency_ms_sum=400,
        )

        resp = admin_client.get("/agentcc/spend-summary/?period=monthly")
        assert resp.status_code == status.HTTP_200_OK
        org_data = resp.json()["result"]["orgs"][str(organization.id)]
        assert org_data["total_spend"] == pytest.approx(2.0)
        assert org_data["per_key"]["combo-service"] == pytest.approx(2.0)
        assert org_data["per_model"]["gpt-4o"] == pytest.approx(2.0)


@pytest.mark.django_db
class TestProvider24hUnstoredBuckets:
    def test_metric_buckets_fold_into_provider_24h_summary(self, organization):
        now = timezone.now()
        since = now - timedelta(hours=24)
        AgentccRequestMetricBucket.no_workspace_objects.create(
            organization=organization,
            bucket_start=now - timedelta(hours=1),
            provider="openai",
            model="gpt-4o",
            request_count=5,
            error_count=1,
            latency_ms_sum=1000,
        )
        # Older than 24h should be excluded.
        AgentccRequestMetricBucket.no_workspace_objects.create(
            organization=organization,
            bucket_start=now - timedelta(hours=30),
            provider="openai",
            model="gpt-4o",
            request_count=9,
            error_count=9,
            latency_ms_sum=9000,
        )

        req = SimpleNamespace(workspace=None)
        rows = list(
            _metric_buckets_in_scope(req, organization, since)
            .values("provider", "workspace_id")
            .annotate(
                request_count=Sum("request_count"),
                latency_sum=Sum("latency_ms_sum"),
                latency_count=Sum("request_count"),
                error_count=Sum("error_count"),
            )
        )
        summary = _summarize_provider_stats(rows, None, set())
        assert summary["request_count"] == 5
        assert summary["avg_latency_ms"] == pytest.approx(200.0)
        assert summary["error_rate"] == pytest.approx(20.0)
