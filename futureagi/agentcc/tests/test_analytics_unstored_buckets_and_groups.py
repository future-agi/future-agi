"""Analytics tabs counting unstored metric buckets, and the group_by choices."""

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import patch

import pytest
from rest_framework import status

from agentcc.models import AgentccRequestLog, AgentccRequestMetricBucket
from agentcc.services.analytics import (
    get_cost_breakdown,
    get_error_breakdown,
    get_latency_stats,
    get_model_comparison,
    get_usage_timeseries,
)

T0 = datetime(2026, 11, 9, 9, 0, tzinfo=UTC)
PERIOD_START = T0 - timedelta(hours=1)
PERIOD_END = T0 + timedelta(hours=1)
WINDOW = f"start={PERIOD_START.isoformat()}&end={PERIOD_END.isoformat()}".replace(
    "+", "%2B"
)
ANALYTICS = "/agentcc/analytics/"


def _logs(organization):
    return AgentccRequestLog.no_workspace_objects.filter(organization=organization)


def _buckets(organization):
    return AgentccRequestMetricBucket.no_workspace_objects.filter(
        organization=organization
    )


def _log(organization, **fields):
    defaults = {
        "organization": organization,
        "request_id": f"req-{uuid.uuid4().hex[:12]}",
        "model": "gpt-4o",
        "provider": "openai",
        "cost": Decimal("0"),
        "started_at": T0 + timedelta(minutes=10),
        "status_code": 200,
    }
    return AgentccRequestLog.no_workspace_objects.create(**{**defaults, **fields})


def _bucket(organization, **fields):
    defaults = {
        "organization": organization,
        "bucket_start": T0 + timedelta(minutes=5),
        "api_key_id": "key-1",
        "model": "gpt-4o",
        "provider": "openai",
    }
    return AgentccRequestMetricBucket.no_workspace_objects.create(
        **{**defaults, **fields}
    )


def _by_name(breakdown, field):
    return {row["name"]: row[field] for row in breakdown}


@pytest.mark.django_db
class TestCostBreakdownBuckets:
    def test_counts_buckets_when_no_log_is_stored(self, user):
        org = user.organization
        _bucket(org, request_count=4, cost=Decimal("2.500000"))
        _bucket(
            org,
            model="claude-3",
            provider="anthropic",
            request_count=2,
            cost=Decimal("1.000000"),
        )

        result = get_cost_breakdown(
            _logs(org),
            PERIOD_START,
            PERIOD_END,
            "model",
            metric_buckets=_buckets(org),
        )

        assert float(result["total_cost"]) == pytest.approx(3.5)
        assert result["priced_request_count"] == 6
        assert [row["name"] for row in result["breakdown"]] == ["gpt-4o", "claude-3"]
        assert _by_name(result["breakdown"], "request_count") == {
            "gpt-4o": 4,
            "claude-3": 2,
        }
        percentages = _by_name(result["breakdown"], "percentage")
        assert percentages["gpt-4o"] == pytest.approx(71.43)

    def test_merges_stored_and_unstored_rows_of_one_model(self, user):
        org = user.organization
        _log(org, cost=Decimal("1.250000"), total_tokens=10)
        _bucket(org, request_count=2, cost=Decimal("0.750000"), total_tokens=20)

        result = get_cost_breakdown(
            _logs(org),
            PERIOD_START,
            PERIOD_END,
            "model",
            metric_buckets=_buckets(org),
        )

        assert len(result["breakdown"]) == 1
        row = result["breakdown"][0]
        assert row["name"] == "gpt-4o"
        assert row["request_count"] == 3
        assert row["total_tokens"] == 30
        assert float(row["total_cost"]) == pytest.approx(2.0)
        assert float(result["total_cost"]) == pytest.approx(2.0)

    def test_groups_by_billing_mode(self, user):
        org = user.organization
        _log(org, billing_mode="managed", cost=Decimal("1.000000"))
        _log(org, billing_mode="byok", cost=Decimal("2.000000"))
        _log(org, billing_mode=None, cost=Decimal("0.500000"))
        _bucket(org, request_count=3, cost=Decimal("0.300000"))

        result = get_cost_breakdown(
            _logs(org),
            PERIOD_START,
            PERIOD_END,
            "billing_mode",
            metric_buckets=_buckets(org),
        )

        assert result["group_by"] == "billing_mode"
        assert _by_name(result["breakdown"], "request_count") == {
            "Own key": 1,
            "Future AGI credits": 1,
            "unknown": 4,
        }
        costs = {
            name: float(cost)
            for name, cost in _by_name(result["breakdown"], "total_cost").items()
        }
        assert costs == pytest.approx(
            {"Own key": 2.0, "Future AGI credits": 1.0, "unknown": 0.8}
        )

    def test_api_key_grouping_keeps_bucket_key(self, user):
        org = user.organization
        _log(org, api_key_id="key-1", cost=Decimal("1.000000"))
        _bucket(org, api_key_id="key-2", request_count=2, cost=Decimal("3.000000"))

        result = get_cost_breakdown(
            _logs(org),
            PERIOD_START,
            PERIOD_END,
            "api_key_id",
            metric_buckets=_buckets(org),
        )

        assert _by_name(result["breakdown"], "request_count") == {
            "key-2": 2,
            "key-1": 1,
        }


@pytest.mark.django_db
class TestLatencyStatsBuckets:
    def test_weights_average_and_counts_bucket_requests(self, user):
        org = user.organization
        _log(org, latency_ms=100)
        _bucket(org, request_count=3, latency_ms_sum=900)

        result = get_latency_stats(
            _logs(org),
            PERIOD_START,
            PERIOD_END,
            "hour",
            metric_buckets=_buckets(org),
        )

        assert result["summary"]["total_requests"] == 4
        assert result["summary"]["avg_ms"] == pytest.approx(250.0)
        assert result["summary"]["p50_ms"] == pytest.approx(100.0)
        busy = [row for row in result["timeseries"] if row["request_count"]]
        assert len(busy) == 1
        assert busy[0]["bucket"] == T0
        assert busy[0]["request_count"] == 4
        assert busy[0]["avg_ms"] == pytest.approx(250.0)

    def test_adds_a_timeseries_point_for_a_bucket_only_hour(self, user):
        org = user.organization
        _bucket(
            org,
            bucket_start=PERIOD_START + timedelta(minutes=5),
            request_count=2,
            latency_ms_sum=400,
        )

        result = get_latency_stats(
            _logs(org),
            PERIOD_START,
            PERIOD_END,
            "hour",
            metric_buckets=_buckets(org),
        )

        assert result["summary"]["total_requests"] == 2
        assert result["summary"]["avg_ms"] == pytest.approx(200.0)
        busy = [row for row in result["timeseries"] if row["request_count"]]
        assert [(row["bucket"], row["avg_ms"]) for row in busy] == [
            (PERIOD_START, 200.0)
        ]


LATENCY_SUMMARY_FIELDS = ("p50_ms", "p90_ms", "p95_ms", "p99_ms", "min_ms", "max_ms")
LATENCY_POINT_FIELDS = ("p50_ms", "p95_ms", "p99_ms", "min_ms", "max_ms")


@pytest.mark.django_db
class TestLatencyUnmeasuredWhenNothingIsStored:
    def test_summary_and_points_are_unknown_with_log_storage_off(self, user):
        org = user.organization
        _bucket(org, request_count=2, latency_ms_sum=400)

        result = get_latency_stats(
            _logs(org),
            PERIOD_START,
            PERIOD_END,
            "hour",
            metric_buckets=_buckets(org),
        )

        summary = result["summary"]
        assert summary["total_requests"] == 2
        assert summary["avg_ms"] == pytest.approx(200.0)
        assert {field: summary[field] for field in LATENCY_SUMMARY_FIELDS} == (
            dict.fromkeys(LATENCY_SUMMARY_FIELDS)
        )
        busy = [row for row in result["timeseries"] if row["request_count"]]
        assert len(busy) == 1
        assert busy[0]["avg_ms"] == pytest.approx(200.0)
        assert {field: busy[0][field] for field in LATENCY_POINT_FIELDS} == (
            dict.fromkeys(LATENCY_POINT_FIELDS)
        )

    def test_bucket_only_hour_is_unknown_beside_a_stored_hour(self, user):
        org = user.organization
        _log(org, latency_ms=100)
        _bucket(
            org,
            bucket_start=PERIOD_START + timedelta(minutes=5),
            request_count=2,
            latency_ms_sum=400,
        )

        result = get_latency_stats(
            _logs(org),
            PERIOD_START,
            PERIOD_END,
            "hour",
            metric_buckets=_buckets(org),
        )

        summary = result["summary"]
        assert summary["total_requests"] == 3
        assert summary["p95_ms"] == pytest.approx(100.0)
        assert summary["min_ms"] == 100
        assert summary["max_ms"] == 100
        points = {
            row["bucket"]: row for row in result["timeseries"] if row["request_count"]
        }
        assert points[PERIOD_START]["p95_ms"] is None
        assert points[PERIOD_START]["min_ms"] is None
        assert points[T0]["p95_ms"] == pytest.approx(100.0)
        assert points[T0]["min_ms"] == 100

    def test_stored_only_latency_is_unchanged(self, user):
        org = user.organization
        _log(org, latency_ms=100)
        _log(org, latency_ms=300)

        result = get_latency_stats(
            _logs(org),
            PERIOD_START,
            PERIOD_END,
            "hour",
            metric_buckets=_buckets(org),
        )

        summary = result["summary"]
        assert summary["total_requests"] == 2
        assert summary["min_ms"] == 100
        assert summary["max_ms"] == 300
        assert summary["p50_ms"] == pytest.approx(300.0)
        assert summary["p95_ms"] == pytest.approx(300.0)
        busy = [row for row in result["timeseries"] if row["request_count"]]
        assert busy[0]["p95_ms"] == pytest.approx(300.0)
        assert busy[0]["min_ms"] == 100

    def test_empty_range_keeps_zero_latency(self, user):
        org = user.organization

        result = get_latency_stats(
            _logs(org),
            PERIOD_START,
            PERIOD_END,
            "hour",
            metric_buckets=_buckets(org),
        )

        summary = result["summary"]
        assert summary["total_requests"] == 0
        assert summary["avg_ms"] == 0.0
        assert {field: summary[field] for field in LATENCY_SUMMARY_FIELDS} == {
            "p50_ms": 0.0,
            "p90_ms": 0.0,
            "p95_ms": 0.0,
            "p99_ms": 0.0,
            "min_ms": 0,
            "max_ms": 0,
        }
        assert result["timeseries"]
        assert all(row["p95_ms"] == 0.0 for row in result["timeseries"])


@pytest.mark.django_db
class TestErrorBreakdownBuckets:
    def test_counts_bucket_requests_and_errors(self, user):
        org = user.organization
        _log(org, status_code=500, is_error=True, error_message="upstream failed")
        _log(org)
        _bucket(org, request_count=5, error_count=2)

        result = get_error_breakdown(
            _logs(org),
            PERIOD_START,
            PERIOD_END,
            "hour",
            "status_code",
            metric_buckets=_buckets(org),
        )

        assert result["total_requests"] == 7
        assert result["total_errors"] == 3
        assert result["overall_error_rate"] == pytest.approx(42.86)
        assert _by_name(result["breakdown"], "error_count") == {
            "unknown": 2,
            "500": 1,
        }
        samples = _by_name(result["breakdown"], "sample_error_message")
        assert samples == {"unknown": "", "500": "upstream failed"}
        assert sum(row["error_count"] for row in result["error_timeseries"]) == 3
        assert sum(row["total_count"] for row in result["error_timeseries"]) == 7

    def test_bucket_without_errors_adds_no_group(self, user):
        org = user.organization
        _log(org, status_code=429, is_error=True)
        _bucket(org, request_count=5, error_count=0)

        result = get_error_breakdown(
            _logs(org),
            PERIOD_START,
            PERIOD_END,
            "hour",
            "status_code",
            metric_buckets=_buckets(org),
        )

        assert [row["name"] for row in result["breakdown"]] == ["429"]
        assert result["total_requests"] == 6

    def test_groups_by_error_category(self, user):
        org = user.organization
        _log(org, status_code=429, is_error=True, error_category="rate_limit")
        _log(org, status_code=429, is_error=True, error_category="rate_limit")
        _log(org, status_code=401, is_error=True, error_category="auth")

        result = get_error_breakdown(
            _logs(org),
            PERIOD_START,
            PERIOD_END,
            "hour",
            "error_category",
        )

        assert result["group_by"] == "error_category"
        assert _by_name(result["breakdown"], "error_count") == {
            "rate_limit": 2,
            "auth": 1,
        }

    def test_groups_by_billing_mode(self, user):
        org = user.organization
        _log(org, status_code=500, is_error=True, billing_mode="managed")
        _log(org, status_code=500, is_error=True, billing_mode="byok")
        _log(org, status_code=500, is_error=True, billing_mode="byok")

        result = get_error_breakdown(
            _logs(org),
            PERIOD_START,
            PERIOD_END,
            "hour",
            "billing_mode",
        )

        assert _by_name(result["breakdown"], "error_count") == {
            "Own key": 2,
            "Future AGI credits": 1,
        }


@pytest.mark.django_db
class TestModelComparisonBuckets:
    def test_merges_bucket_counters_into_model_rows(self, user):
        org = user.organization
        _log(
            org,
            latency_ms=100,
            input_tokens=10,
            output_tokens=20,
            total_tokens=30,
            cost=Decimal("1.000000"),
        )
        _bucket(
            org,
            request_count=3,
            input_tokens=30,
            output_tokens=60,
            total_tokens=90,
            latency_ms_sum=900,
            cost=Decimal("1.500000"),
            error_count=1,
            cache_hit_count=1,
        )
        _bucket(org, model="claude-3", provider="anthropic", request_count=2)

        result = get_model_comparison(
            _logs(org), PERIOD_START, PERIOD_END, metric_buckets=_buckets(org)
        )

        models = {row["model"]: row for row in result["models"]}
        assert [row["model"] for row in result["models"]] == ["gpt-4o", "claude-3"]
        gpt = models["gpt-4o"]
        assert gpt["request_count"] == 4
        assert gpt["total_tokens"] == 120
        assert gpt["avg_input_tokens"] == pytest.approx(10.0)
        assert gpt["avg_output_tokens"] == pytest.approx(20.0)
        assert gpt["avg_latency_ms"] == pytest.approx(250.0)
        assert float(gpt["total_cost"]) == pytest.approx(2.5)
        assert gpt["error_count"] == 1
        assert gpt["error_rate"] == pytest.approx(25.0)
        assert gpt["cache_hit_rate"] == pytest.approx(25.0)
        assert gpt["provider"] == "openai"
        assert models["claude-3"]["request_count"] == 2
        assert models["claude-3"]["provider"] == "anthropic"

    def test_bucket_only_model_has_unknown_percentiles(self, user):
        org = user.organization
        _log(org, latency_ms=100)
        _bucket(
            org,
            model="claude-3",
            provider="anthropic",
            request_count=2,
            latency_ms_sum=400,
        )

        result = get_model_comparison(
            _logs(org), PERIOD_START, PERIOD_END, metric_buckets=_buckets(org)
        )

        models = {row["model"]: row for row in result["models"]}
        claude = models["claude-3"]
        assert claude["request_count"] == 2
        assert claude["avg_latency_ms"] == pytest.approx(200.0)
        assert claude["p50_latency_ms"] is None
        assert claude["p95_latency_ms"] is None
        assert claude["p99_latency_ms"] is None
        assert models["gpt-4o"]["p95_latency_ms"] == pytest.approx(100.0)

    def test_dominant_provider_counts_bucket_requests(self, user):
        org = user.organization
        _log(org, provider="openai")
        _bucket(org, provider="azure", request_count=5)

        result = get_model_comparison(
            _logs(org), PERIOD_START, PERIOD_END, metric_buckets=_buckets(org)
        )

        assert result["models"][0]["provider"] == "azure"

    def test_models_filter_applies_to_buckets(self, user):
        org = user.organization
        _bucket(org, request_count=3)
        _bucket(org, model="claude-3", provider="anthropic", request_count=2)

        result = get_model_comparison(
            _logs(org),
            PERIOD_START,
            PERIOD_END,
            ["claude-3"],
            metric_buckets=_buckets(org),
        )

        assert [row["model"] for row in result["models"]] == ["claude-3"]


@pytest.mark.django_db
class TestUsageTimeseriesBillingMode:
    def test_groups_by_billing_mode(self, user):
        org = user.organization
        _log(org, billing_mode="managed")
        _log(org, billing_mode="byok")
        _log(org, billing_mode="byok")
        _bucket(org, request_count=4)

        result = get_usage_timeseries(
            _logs(org),
            PERIOD_START,
            PERIOD_END,
            "hour",
            "billing_mode",
            metric_buckets=_buckets(org),
        )

        assert result["group_by"] == "billing_mode"
        totals = {
            name: sum(row["request_count"] for row in rows)
            for name, rows in result["groups"].items()
        }
        assert totals == {"Future AGI credits": 1, "Own key": 2, "unknown": 4}


@pytest.mark.django_db
@pytest.mark.parametrize(
    "call",
    [
        lambda logs: get_usage_timeseries(
            logs, PERIOD_START, PERIOD_END, "hour", "bogus"
        ),
        lambda logs: get_cost_breakdown(logs, PERIOD_START, PERIOD_END, "bogus"),
        lambda logs: get_error_breakdown(
            logs, PERIOD_START, PERIOD_END, "hour", "bogus"
        ),
    ],
    ids=["usage", "cost", "errors"],
)
def test_unknown_group_by_is_refused(user, call):
    with pytest.raises(ValueError, match="group_by must be one of"):
        call(_logs(user.organization))


@pytest.mark.django_db
@pytest.mark.parametrize(
    "path", ["usage-timeseries", "cost-breakdown", "error-breakdown"]
)
def test_unknown_group_by_returns_400(auth_client, path):
    with patch("agentcc.views.analytics.logger") as logger:
        response = auth_client.get(f"{ANALYTICS}{path}/?{WINDOW}&group_by=bogus")

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert "group_by must be one of" in str(response.json())
    logger.exception.assert_not_called()


@pytest.mark.django_db
@pytest.mark.parametrize(
    "path,group_by",
    [
        ("usage-timeseries", "billing_mode"),
        ("cost-breakdown", "billing_mode"),
        ("error-breakdown", "billing_mode"),
        ("error-breakdown", "error_category"),
    ],
)
def test_new_group_by_choices_are_accepted(auth_client, path, group_by):
    response = auth_client.get(f"{ANALYTICS}{path}/?{WINDOW}&group_by={group_by}")

    assert response.status_code == status.HTTP_200_OK
    assert response.json()["result"]["group_by"] == group_by


@pytest.mark.django_db
class TestAnalyticsViewsReadBuckets:
    def test_tabs_count_buckets_when_no_log_is_stored(self, auth_client, user):
        _bucket(
            user.organization,
            request_count=4,
            error_count=1,
            latency_ms_sum=800,
            cost=Decimal("2.000000"),
        )

        cost = auth_client.get(f"{ANALYTICS}cost-breakdown/?{WINDOW}")
        latency = auth_client.get(f"{ANALYTICS}latency-stats/?{WINDOW}")
        errors = auth_client.get(f"{ANALYTICS}error-breakdown/?{WINDOW}")
        models = auth_client.get(f"{ANALYTICS}model-comparison/?{WINDOW}")

        for response in (cost, latency, errors, models):
            assert response.status_code == status.HTTP_200_OK
        assert float(cost.json()["result"]["total_cost"]) == pytest.approx(2.0)
        assert latency.json()["result"]["summary"]["total_requests"] == 4
        assert latency.json()["result"]["summary"]["avg_ms"] == pytest.approx(200.0)
        assert latency.json()["result"]["summary"]["p95_ms"] is None
        assert errors.json()["result"]["total_requests"] == 4
        assert errors.json()["result"]["total_errors"] == 1
        model_rows = models.json()["result"]["models"]
        assert [(row["model"], row["request_count"]) for row in model_rows] == [
            ("gpt-4o", 4)
        ]
        assert model_rows[0]["p95_latency_ms"] is None

    def test_api_key_filter_applies_to_buckets(self, auth_client, user):
        _bucket(user.organization, api_key_id="key-1", request_count=4)
        _bucket(user.organization, api_key_id="key-2", request_count=6)

        response = auth_client.get(
            f"{ANALYTICS}latency-stats/?{WINDOW}&api_key_id=key-2"
        )

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["result"]["summary"]["total_requests"] == 6
