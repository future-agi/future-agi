"""Cost, Latency, Errors and Models count requests whose log is not stored."""

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from rest_framework import status

from agentcc.models import AgentccAPIKey, AgentccRequestLog, AgentccRequestMetricBucket
from agentcc.services.analytics import (
    get_cost_breakdown,
    get_error_breakdown,
    get_latency_stats,
    get_model_comparison,
    get_overview_kpis,
    get_usage_timeseries,
)

T0 = datetime(2026, 11, 9, 9, 0, tzinfo=UTC)
START = T0 - timedelta(hours=1)
END = T0 + timedelta(hours=1)
ANALYTICS = "/agentcc/analytics/"
PERCENTILES = ("p50_ms", "p95_ms", "p99_ms")

pytestmark = pytest.mark.django_db


@pytest.fixture
def org(user):
    return user.organization


def _log(org, **fields):
    defaults = {
        "organization": org,
        "request_id": f"req-{uuid.uuid4().hex[:12]}",
        "model": "gpt-4o",
        "provider": "openai",
        "cost": Decimal("0"),
        "started_at": T0 + timedelta(minutes=10),
        "status_code": 200,
    }
    return AgentccRequestLog.no_workspace_objects.create(**{**defaults, **fields})


def _counter(org, **fields):
    defaults = {
        "organization": org,
        "bucket_start": T0 + timedelta(minutes=5),
        "api_key_id": "key-1",
        "model": "gpt-4o",
        "provider": "openai",
    }
    return AgentccRequestMetricBucket.no_workspace_objects.create(
        **{**defaults, **fields}
    )


def _read(function, org, *args, **kwargs):
    return function(
        AgentccRequestLog.no_workspace_objects.filter(organization=org),
        START,
        END,
        *args,
        metric_buckets=AgentccRequestMetricBucket.no_workspace_objects.filter(
            organization=org
        ),
        **kwargs,
    )


def _by_name(result, field):
    return {row["name"]: row[field] for row in result["breakdown"]}


class TestUsage:
    def test_a_group_has_one_series_for_stored_and_counted_requests(self, org):
        for model in ("gpt-4o", ""):
            _log(org, model=model)
            _counter(org, model=model, request_count=2)
        _counter(org, model="counted", request_count=3)

        groups = _read(get_usage_timeseries, org, "hour", "model")["groups"]

        assert {
            name: sum(row["request_count"] for row in series)
            for name, series in groups.items()
        } == {"gpt-4o": 3, "unknown": 3, "counted": 3}
        fields = {tuple(sorted(row)) for series in groups.values() for row in series}
        assert len(fields) == 1


class TestCost:
    def test_adds_the_counters_to_the_totals_and_to_their_model(self, org):
        _log(org, cost=Decimal("1.25"), total_tokens=10)
        _counter(org, request_count=2, cost=Decimal("0.75"), total_tokens=20)
        _counter(org, model="other-model", request_count=1, cost=Decimal("6"))

        result = _read(get_cost_breakdown, org, "model")

        assert Decimal(result["total_cost"]) == 8
        assert result["priced_request_count"] == 4
        assert result["unstored_requests"] == 3
        assert [row["name"] for row in result["breakdown"]] == [
            "other-model",
            "gpt-4o",
        ]
        merged = result["breakdown"][1]
        assert (merged["request_count"], merged["total_tokens"]) == (3, 30)
        assert Decimal(merged["total_cost"]) == 2
        assert _by_name(result, "percentage") == {"other-model": 75.0, "gpt-4o": 25.0}

    def test_requests_without_a_price_stay_without_one(self, org):
        _counter(org, model="no-price", request_count=5, unpriced_request_count=5)
        _counter(
            org,
            model="some-price",
            request_count=4,
            unpriced_request_count=1,
            cost=Decimal("3"),
        )

        result = _read(get_cost_breakdown, org, "model")

        assert (result["priced_request_count"], result["unpriced_requests"]) == (3, 6)
        priced, unpriced = result["breakdown"]
        assert (priced["name"], priced["unpriced_requests"]) == ("some-price", 1)
        assert Decimal(priced["avg_cost_per_request"]) == 1
        assert (unpriced["name"], unpriced["total_cost"]) == ("no-price", None)

    def test_a_key_is_named_although_none_of_its_requests_is_stored(self, org):
        _counter(org, api_key_id="gw-key", request_count=2, cost=Decimal("3"))
        AgentccAPIKey.no_workspace_objects.create(
            organization=org, gateway_key_id="gw-key", name="Support bot"
        )

        result = _read(get_cost_breakdown, org, "api_key_id", organization_id=org.id)

        assert _by_name(result, "request_count") == {"Support bot": 2}

    def test_a_key_is_listed_although_none_of_its_requests_is_stored(self, org):
        _log(org, api_key_id="key-1", cost=Decimal("1"))
        _counter(org, api_key_id="key-1", request_count=1, cost=Decimal("0.5"))
        _counter(org, api_key_id="gw-key", request_count=2, cost=Decimal("3"))

        result = _read(get_cost_breakdown, org, "api_key_id")

        assert _by_name(result, "request_count") == {"gw-key": 2, "key-1": 2}

    @pytest.mark.parametrize("group_by", ["user_id", "billing_mode", "application"])
    def test_what_the_counters_do_not_hold_is_unknown(self, org, group_by):
        _log(org, user_id="", billing_mode=None, cost=Decimal("1"))
        _counter(org, request_count=3, cost=Decimal("0.5"))

        result = _read(get_cost_breakdown, org, group_by)

        assert _by_name(result, "request_count") == {"unknown": 4}

    def test_the_lowest_groups_still_fold_into_other(self, org):
        for index in range(3):
            _log(org, model=f"stored-{index}", cost=Decimal(index + 1))
        _counter(org, model="counted", request_count=7, cost=Decimal("50"))

        result = _read(get_cost_breakdown, org, "model", 2)

        assert _by_name(result, "request_count") == {
            "counted": 7,
            "stored-2": 1,
            "Other": 2,
        }


class TestLatency:
    def test_the_average_counts_all_and_the_percentiles_the_stored(self, org):
        _log(org, latency_ms=100)
        _counter(org, request_count=3, latency_ms_sum=900)

        result = _read(get_latency_stats, org, "hour")

        summary = result["summary"]
        assert (summary["total_requests"], summary["stored_requests"]) == (4, 1)
        assert summary["avg_ms"] == pytest.approx(250)
        assert (summary["p50_ms"], summary["min_ms"], summary["max_ms"]) == (
            100,
            100,
            100,
        )
        (busy,) = [row for row in result["timeseries"] if row["request_count"]]
        assert (busy["bucket"], busy["request_count"]) == (T0, 4)
        assert busy["avg_ms"] == pytest.approx(250)
        assert busy["p95_ms"] == 100

    def test_an_hour_without_a_stored_request_has_no_percentiles(self, org):
        _log(org, latency_ms=100)
        _counter(
            org,
            bucket_start=START + timedelta(minutes=5),
            request_count=2,
            latency_ms_sum=400,
        )

        result = _read(get_latency_stats, org, "hour")

        assert result["summary"]["p95_ms"] == 100
        counted, stored = result["timeseries"][:2]
        assert (counted["bucket"], counted["avg_ms"]) == (START, 200)
        assert [counted[field] for field in PERCENTILES] == [None] * 3
        assert [stored[field] for field in PERCENTILES] == [100] * 3

    def test_without_a_stored_request_only_the_average_is_known(self, org):
        _counter(org, request_count=2, latency_ms_sum=400)
        _counter(org, model="b", request_count=2, latency_ms_sum=1000)

        summary = _read(get_latency_stats, org, "hour")["summary"]

        assert summary == {
            "avg_ms": 350,
            "min_ms": None,
            "max_ms": None,
            "p50_ms": None,
            "p90_ms": None,
            "p95_ms": None,
            "p99_ms": None,
            "total_requests": 4,
            "stored_requests": 0,
        }

    def test_an_empty_range_reads_as_before(self, org):
        summary = _read(get_latency_stats, org, "hour")["summary"]

        assert summary["total_requests"] == 0
        assert summary["p95_ms"] == 0
        assert summary["max_ms"] == 0


class TestErrors:
    def test_adds_the_counters_to_the_totals_and_to_the_hours(self, org):
        _log(org, status_code=500, is_error=True, error_message="upstream failed")
        _log(org)
        _counter(org, request_count=5, error_count=2)
        _counter(org, bucket_start=START, request_count=1, error_count=1)

        result = _read(get_error_breakdown, org, "hour", "status_code")

        assert (result["total_requests"], result["total_errors"]) == (8, 4)
        assert result["overall_error_rate"] == 50
        assert result["unstored_errors"] == 3
        assert _by_name(result, "error_count") == {"unknown": 3, "500": 1}
        assert _by_name(result, "percentage_of_errors") == {"unknown": 75, "500": 25}
        assert _by_name(result, "sample_error_message") == {
            "unknown": "",
            "500": "upstream failed",
        }
        hours = [
            (row["error_count"], row["total_count"], row["error_rate"])
            for row in result["error_timeseries"][:2]
        ]
        assert hours == [(1, 1, 100), (3, 7, 42.86)]

    def test_a_model_keeps_its_message_and_gets_the_counted_errors(self, org):
        _log(org, status_code=500, is_error=True, error_message="upstream failed")
        _counter(org, bucket_start=START, request_count=4, error_count=2)
        _counter(org, model="b", request_count=9, error_count=1)
        _counter(org, model="healthy", request_count=9)

        result = _read(get_error_breakdown, org, "hour", "model")

        assert _by_name(result, "error_count") == {"gpt-4o": 3, "b": 1}
        first = result["breakdown"][0]
        assert first["sample_error_message"] == "upstream failed"
        assert first["first_seen"] == START.isoformat()
        assert first["last_seen"] == (T0 + timedelta(minutes=10)).isoformat()

    def test_counters_lift_a_group_the_stored_errors_put_last(self, org):
        for model, errors in (("a", 3), ("b", 2), ("c", 1)):
            for _ in range(errors):
                _log(org, model=model, status_code=500, is_error=True)
        _counter(org, model="c", request_count=9, error_count=9)

        result = _read(get_error_breakdown, org, "hour", "model", 2)

        assert _by_name(result, "error_count") == {"c": 10, "a": 3}


class TestModels:
    def test_averages_are_weighted_by_all_requests(self, org):
        _log(
            org,
            latency_ms=100,
            input_tokens=10,
            output_tokens=20,
            total_tokens=30,
            cost=Decimal("1"),
            guardrail_triggered=True,
        )
        _counter(
            org,
            request_count=3,
            input_tokens=90,
            output_tokens=180,
            total_tokens=270,
            latency_ms_sum=900,
            cost=Decimal("1.5"),
            error_count=1,
            cache_hit_count=1,
        )

        (row,) = _read(get_model_comparison, org)["models"]

        assert (row["request_count"], row["stored_requests"]) == (4, 1)
        assert row["total_tokens"] == 300
        assert (row["avg_input_tokens"], row["avg_output_tokens"]) == (25, 50)
        assert row["avg_latency_ms"] == 250
        assert Decimal(row["total_cost"]) == Decimal("2.5")
        assert (row["error_rate"], row["cache_hit_rate"]) == (25, 25)
        assert row["tokens_per_second"] == 300
        # From the one stored request: the counters hold neither.
        assert (row["p95_latency_ms"], row["guardrail_trigger_rate"]) == (100, 100)

    def test_a_model_without_a_stored_request(self, org):
        _log(org, model="stored")
        _counter(org, provider="azure", request_count=2, latency_ms_sum=400)
        _counter(org, provider="openai", request_count=5, latency_ms_sum=1000)

        rows = _read(get_model_comparison, org)["models"]

        assert [row["model"] for row in rows] == ["gpt-4o", "stored"]
        counted = rows[0]
        assert (counted["request_count"], counted["avg_latency_ms"]) == (7, 200)
        assert counted["provider"] == "openai"
        assert counted["p50_latency_ms"] is None
        assert counted["p95_latency_ms"] is None
        assert counted["guardrail_trigger_rate"] is None

    def test_the_most_common_provider_counts_both(self, org):
        _log(org, provider="openai")
        _counter(org, provider="azure", request_count=5)

        assert _read(get_model_comparison, org)["models"][0]["provider"] == "azure"

    def test_the_models_filter_holds_for_the_counters(self, org):
        _counter(org, request_count=3)
        _counter(org, model="b", request_count=2)

        rows = _read(get_model_comparison, org, ["b"])["models"]

        assert [row["model"] for row in rows] == ["b"]


class TestEndpoints:
    def _get(self, client, path, **params):
        response = client.get(
            f"{ANALYTICS}{path}/",
            {"start": START.isoformat(), "end": END.isoformat(), **params},
        )
        assert response.status_code == status.HTTP_200_OK
        return response.json()["result"]

    def test_every_tab_agrees_with_the_overview(self, auth_client, org):
        _log(org, status_code=500, is_error=True, cost=Decimal("1"), latency_ms=100)
        _counter(
            org,
            request_count=4,
            error_count=1,
            latency_ms_sum=900,
            cost=Decimal("2"),
        )

        overview = self._get(auth_client, "overview")
        cost = self._get(auth_client, "cost-breakdown")
        latency = self._get(auth_client, "latency-stats")["summary"]
        errors = self._get(auth_client, "error-breakdown")
        (model,) = self._get(auth_client, "model-comparison")["models"]

        requests = overview["total_requests"]["value"]
        assert requests == 5
        assert cost["breakdown"][0]["request_count"] == requests
        assert latency["total_requests"] == requests
        assert errors["total_requests"] == requests
        assert model["request_count"] == requests
        spent = Decimal(overview["total_cost"]["value"])
        assert spent == 3
        assert Decimal(cost["total_cost"]) == spent
        assert Decimal(model["total_cost"]) == spent
        assert latency["avg_ms"] == overview["avg_latency_ms"]["value"] == 200
        assert errors["overall_error_rate"] == overview["error_rate"]["value"] == 40

    def test_the_key_filter_holds_for_the_counters(self, auth_client, org):
        _counter(org, api_key_id="key-1", request_count=4)
        _counter(org, api_key_id="key-2", request_count=6)

        result = self._get(auth_client, "latency-stats", api_key_id="key-2")

        assert result["summary"]["total_requests"] == 6


def test_ranges_that_meet_count_a_minute_once(org):
    _counter(org, bucket_start=T0, request_count=5)
    logs = AgentccRequestLog.no_workspace_objects.filter(organization=org)
    counters = AgentccRequestMetricBucket.no_workspace_objects.filter(organization=org)

    def requests(start, end):
        cost = get_cost_breakdown(logs, start, end, "model", metric_buckets=counters)
        latency = get_latency_stats(logs, start, end, "hour", metric_buckets=counters)
        models = get_model_comparison(logs, start, end, metric_buckets=counters)
        overview = get_overview_kpis(logs, start, end, metric_buckets=counters)
        return (
            cost["unstored_requests"],
            latency["summary"]["total_requests"],
            sum(row["request_count"] for row in models["models"]),
            overview["total_requests"]["value"],
        )

    assert requests(START, T0) == (0, 0, 0, 0)
    assert requests(T0, END) == (5, 5, 5, 5)


def test_a_counter_below_zero_does_not_fail_the_tabs(org):
    """Nothing writes one. A row that was changed by hand can hold it."""
    _log(org, latency_ms=100)
    _counter(org, request_count=-1)

    assert _read(get_latency_stats, org, "hour")["summary"]["avg_ms"] == 0
    assert [row["model"] for row in _read(get_model_comparison, org)["models"]] == [
        "gpt-4o"
    ]
