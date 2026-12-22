"""Latency percentiles count every request in the period, also the slowest."""

from datetime import timedelta

import pytest
from django.db import connection
from django.utils import timezone

from agentcc.models import AgentccRequestLog
from agentcc.services.analytics import _percentiles_of_counts

FAST_MS, SLOW_MS = 100, 5_000
# More requests than one query of the analytics pages ever loaded (100,000).
BUSY_REQUESTS, QUIET_REQUESTS = 100_000, 1_000


def _log_requests(organization, workspace, model, started_at, count):
    """Store ``count`` requests, of which one in ten is slow."""
    first = AgentccRequestLog.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        request_id=f"{model}-0",
        model=model,
        provider="openai",
        status_code=200,
        latency_ms=SLOW_MS,
        started_at=started_at,
    )
    table = connection.ops.quote_name(AgentccRequestLog._meta.db_table)
    columns = [field.column for field in AgentccRequestLog._meta.concrete_fields]
    changed = {
        "id": "gen_random_uuid()",
        "request_id": "model || '-' || n",
        "latency_ms": f"CASE WHEN n %% 10 = 0 THEN {SLOW_MS} ELSE {FAST_MS} END",
    }
    with connection.cursor() as cursor:
        cursor.execute(
            f"INSERT INTO {table} ({', '.join(map(connection.ops.quote_name, columns))}) "
            f"SELECT {', '.join(changed.get(c) or connection.ops.quote_name(c) for c in columns)} "
            f"FROM {table}, generate_series(1, %s) AS n WHERE id = %s",
            [count - 1, first.id],
        )


@pytest.mark.django_db
def test_percentiles_count_the_slowest_requests(auth_client, organization, workspace):
    now = timezone.now()
    quiet_hour = now.replace(minute=0, second=0, microsecond=0) - timedelta(hours=1)
    busy_hour = quiet_hour - timedelta(hours=1)
    _log_requests(organization, workspace, "a-busy", busy_hour, BUSY_REQUESTS)
    _log_requests(organization, workspace, "b-quiet", quiet_hour, QUIET_REQUESTS)

    def get(path, **params):
        response = auth_client.get(f"/agentcc/analytics/{path}/", params)
        assert response.status_code == 200, response.content
        return response.json()["result"]

    period = {"start": (now - timedelta(hours=6)).isoformat(), "end": now.isoformat()}
    expected = {"p50_ms": FAST_MS, "p95_ms": SLOW_MS, "p99_ms": SLOW_MS}

    assert get("overview", **period)["p95_latency_ms"]["value"] == SLOW_MS

    latency = get("latency-stats", granularity="hour", **period)
    assert expected.items() <= latency["summary"].items()
    hours = [hour for hour in latency["timeseries"] if hour["request_count"]]
    assert [hour["request_count"] for hour in hours] == [BUSY_REQUESTS, QUIET_REQUESTS]
    for hour in hours:
        assert expected.items() <= hour.items()

    models = get("model-comparison", **period)["models"]
    assert {model["model"] for model in models} == {"a-busy", "b-quiet"}
    for model in models:
        assert model["p50_latency_ms"] == FAST_MS
        assert model["p95_latency_ms"] == model["p99_latency_ms"] == SLOW_MS

    assert get("attribution", range="24h")["summary"]["p95_latency_ms"] == SLOW_MS


@pytest.mark.django_db
def test_a_percentile_is_the_latency_of_a_real_request(
    auth_client, organization, workspace
):
    """Never a value between two requests, on every page that shows one."""
    started_at = timezone.now() - timedelta(minutes=5)
    for latency_ms in (100, 200, 5_000):
        AgentccRequestLog.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            request_id=f"r-{latency_ms}",
            model="m",
            provider="openai",
            status_code=200,
            latency_ms=latency_ms,
            started_at=started_at,
        )

    def get(path, **params):
        response = auth_client.get(f"/agentcc/analytics/{path}/", params)
        assert response.status_code == 200, response.content
        return response.json()["result"]

    assert get("overview")["p95_latency_ms"]["value"] == 5_000
    latency = get("latency-stats", granularity="hour")
    (hour,) = [hour for hour in latency["timeseries"] if hour["request_count"]]
    (model,) = get("model-comparison")["models"]
    for row, suffix in (
        (latency["summary"], "ms"),
        (hour, "ms"),
        (model, "latency_ms"),
    ):
        assert [row[f"p{p}_{suffix}"] for p in (50, 95, 99)] == [200, 5_000, 5_000]


@pytest.mark.parametrize(
    ("counts", "expected"),
    [
        ([(7, 1)], [7, 7, 7, 7]),
        ([(10, 1), (20, 1)], [10, 20, 20, 20]),
        ([(n, 1) for n in range(1, 21)], [10, 18, 19, 20]),
        ([(5, 18), (50, 1), (500, 1)], [5, 5, 50, 500]),
        ([(5, 1), (50, 98), (500, 1)], [50, 50, 50, 50]),
    ],
    ids=["1 request", "2 requests", "20 requests", "weighted", "weighted middle"],
)
def test_the_rank_is_the_one_of_percentile_disc(counts, expected):
    fractions = (0.50, 0.90, 0.95, 0.99)
    assert _percentiles_of_counts(counts, fractions) == dict(
        zip(fractions, expected, strict=True)
    )
