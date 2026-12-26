"""Overview KPI P95 latency tests for unstored metric buckets."""

from datetime import timedelta
from decimal import Decimal

import pytest
from django.utils import timezone

from agentcc.models import AgentccRequestLog
from agentcc.models.request_metric_bucket import AgentccRequestMetricBucket
from agentcc.services.analytics import get_overview_kpis


def _buckets_qs(organization):
    manager = getattr(
        AgentccRequestMetricBucket,
        "no_workspace_objects",
        AgentccRequestMetricBucket.objects,
    )
    return manager.filter(organization=organization)


@pytest.mark.django_db
def test_overview_p95_is_none_when_only_unstored_buckets_exist(user):
    now = timezone.now().replace(second=0, microsecond=0)
    period_start = now - timedelta(hours=1)
    period_end = now + timedelta(minutes=1)

    manager = getattr(
        AgentccRequestMetricBucket,
        "no_workspace_objects",
        AgentccRequestMetricBucket.objects,
    )
    manager.create(
        organization=user.organization,
        bucket_start=now - timedelta(minutes=5),
        api_key_id="key-1",
        model="gpt-4o",
        provider="openai",
        request_count=5,
        total_tokens=500,
        cost=Decimal("0.050000"),
        latency_ms_sum=1000,
    )

    logs_qs = AgentccRequestLog.no_workspace_objects.filter(
        organization=user.organization
    )
    kpis = get_overview_kpis(
        logs_qs,
        period_start,
        period_end,
        metric_buckets=_buckets_qs(user.organization),
    )

    assert kpis["total_requests"]["value"] == 5
    assert kpis["avg_latency_ms"]["value"] == 200.0
    assert kpis["p95_latency_ms"]["value"] is None
    assert kpis["p95_latency_ms"]["trend"] is None


@pytest.mark.django_db
def test_overview_p95_stays_zero_for_completely_empty_period(user):
    now = timezone.now().replace(second=0, microsecond=0)
    period_start = now - timedelta(hours=1)
    period_end = now + timedelta(minutes=1)

    logs_qs = AgentccRequestLog.no_workspace_objects.filter(
        organization=user.organization
    )
    kpis = get_overview_kpis(
        logs_qs,
        period_start,
        period_end,
        metric_buckets=_buckets_qs(user.organization),
    )

    assert kpis["total_requests"]["value"] == 0
    assert kpis["p95_latency_ms"]["value"] == 0.0
    assert kpis["p95_latency_ms"]["trend"] == 0.0


@pytest.mark.django_db
def test_overview_p95_trend_is_none_when_previous_period_was_unstored(user):
    now = timezone.now().replace(second=0, microsecond=0)
    period_start = now - timedelta(hours=1)
    period_end = now + timedelta(minutes=1)

    manager = getattr(
        AgentccRequestMetricBucket,
        "no_workspace_objects",
        AgentccRequestMetricBucket.objects,
    )
    manager.create(
        organization=user.organization,
        bucket_start=period_start - timedelta(minutes=10),
        api_key_id="key-1",
        model="gpt-4o",
        provider="openai",
        request_count=3,
        total_tokens=300,
        cost=Decimal("0.030000"),
        latency_ms_sum=600,
    )
    AgentccRequestLog.no_workspace_objects.create(
        organization=user.organization,
        request_id="req-stored-1",
        model="gpt-4o",
        provider="openai",
        cost=Decimal("0.010000"),
        started_at=now - timedelta(minutes=5),
        input_tokens=50,
        output_tokens=50,
        total_tokens=100,
        latency_ms=250,
        status_code=200,
    )

    logs_qs = AgentccRequestLog.no_workspace_objects.filter(
        organization=user.organization
    )
    kpis = get_overview_kpis(
        logs_qs,
        period_start,
        period_end,
        metric_buckets=_buckets_qs(user.organization),
    )

    assert kpis["p95_latency_ms"]["value"] == 250.0
    assert kpis["p95_latency_ms"]["trend"] is None


@pytest.mark.django_db
def test_overview_counts_cache_hits_of_stored_and_unstored_requests(user):
    now = timezone.now().replace(second=0, microsecond=0)
    AgentccRequestMetricBucket.no_workspace_objects.create(
        organization=user.organization,
        bucket_start=now - timedelta(minutes=5),
        api_key_id="key-1",
        model="gpt-4o",
        provider="openai",
        request_count=99_999,
        cache_hit_count=33_332,
    )
    AgentccRequestLog.no_workspace_objects.create(
        organization=user.organization,
        request_id="req-cached-1",
        model="gpt-4o",
        provider="openai",
        started_at=now - timedelta(minutes=5),
        latency_ms=2,
        status_code=200,
        cache_hit=True,
    )

    kpis = get_overview_kpis(
        AgentccRequestLog.no_workspace_objects.filter(organization=user.organization),
        now - timedelta(hours=1),
        now + timedelta(minutes=1),
        metric_buckets=_buckets_qs(user.organization),
    )

    # The rate is rounded; 33.33% of 100,000 requests would read 33,330.
    assert kpis["cache_hit_rate"]["value"] == 33.33
    assert kpis["cache_hits"]["value"] == 33_333
