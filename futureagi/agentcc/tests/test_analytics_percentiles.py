"""Latency percentiles count every request in the period, also the slowest."""

from datetime import timedelta

import pytest
from django.db import connection
from django.utils import timezone

from agentcc.models import AgentccRequestLog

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
