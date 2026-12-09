"""Gateway error categories travel from ingestion to Logs and Analytics."""

from datetime import timedelta

import pytest
from django.utils import timezone
from rest_framework import status

from agentcc.models import AgentccRequestLog
from agentcc.services.log_ingestion import ingest_request_logs
from agentcc.tests.test_log_ingestion import gateway_key as gateway_key
from agentcc.tests.test_log_ingestion import meter_entry, v1_entry
from agentcc.tests.test_mcp_tool_call_ingestion import tool_call_entry
from agentcc.tests.test_provider_recent_failures import _openai
from agentcc.tests.test_provider_recent_failures import gateway as gateway
from agentcc.tests.test_provider_recent_failures import openai as openai

pytestmark = [pytest.mark.django_db, pytest.mark.integration, pytest.mark.api]

LOGS_URL = "/agentcc/request-logs/"
ERRORS_URL = "/agentcc/analytics/error-breakdown/"


@pytest.fixture
def logged_at():
    return timezone.now() - timedelta(minutes=1)


def _failure(request_id, at, category=None, *, status_code=429, entry=v1_entry):
    fields = {
        "timestamp": at.isoformat(),
        "provider": "openai",
        "status_code": status_code,
        "is_error": True,
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "total_tokens": 0,
        "error_source": "provider" if category == "provider" else "gateway",
        "error_code": {
            "budget": "budget_exceeded",
            "rate_limit": "rate_limit_exceeded",
            # The upstream's wording does not make its 429 a gateway budget refusal.
            "provider": "budget_exceeded",
        }.get(category),
    }
    if category is not None:
        fields["error_category"] = category
    return entry(request_id, **fields)


@pytest.mark.parametrize(
    ("category", "entry", "expected"),
    [
        pytest.param("budget", v1_entry, "budget", id="budget"),
        pytest.param("rate_limit", v1_entry, "rate_limit", id="rate-limit"),
        pytest.param("provider", meter_entry, "provider", id="provider-v2"),
        pytest.param("denied", v1_entry, None, id="denied"),
        pytest.param("unrecognized", v1_entry, None, id="unknown"),
        pytest.param(None, v1_entry, None, id="omitted"),
    ],
)
def test_ingestion_stores_only_request_entry_error_categories(
    gateway_key, logged_at, category, entry, expected
):
    request_id = "req-category"
    request = _failure(request_id, logged_at, category, entry=entry)
    if category is None:
        # An older entry may still identify the failure by code.
        request["error_code"] = "budget_exceeded"
    assert ingest_request_logs([request]) == 1

    row = AgentccRequestLog.no_workspace_objects.get(request_id=request_id)
    assert getattr(row, "error_category", "<missing column>") == expected


@pytest.fixture
def mixed_logs(gateway_key, logged_at):
    rows = [
        _failure("req-budget-a", logged_at, "budget"),
        _failure("req-budget-b", logged_at, "budget"),
        _failure("req-rate", logged_at, "rate_limit"),
        _failure("req-provider", logged_at, "provider"),
        _failure("req-older", logged_at, status_code=503),
        v1_entry("req-success", timestamp=logged_at.isoformat()),
    ]
    assert ingest_request_logs(rows) == len(rows)


def test_request_logs_filter_on_multiple_error_categories(auth_client, mixed_logs):
    response = auth_client.get(LOGS_URL, {"error_category": "budget,rate_limit"})

    assert response.status_code == status.HTTP_200_OK, response.content
    rows = response.json()["results"]
    assert sorted(row["request_id"] for row in rows) == [
        "req-budget-a",
        "req-budget-b",
        "req-rate",
    ]
    assert {row["request_id"]: row.get("error_category") for row in rows} == {
        "req-budget-a": "budget",
        "req-budget-b": "budget",
        "req-rate": "rate_limit",
    }


def test_error_breakdown_by_category_keeps_the_default_grouping(
    auth_client, mixed_logs, logged_at
):
    window = {
        "start": (logged_at - timedelta(hours=1)).isoformat(),
        "end": (logged_at + timedelta(hours=1)).isoformat(),
    }
    default = auth_client.get(ERRORS_URL, window)
    assert default.status_code == status.HTTP_200_OK, default.content
    default_result = default.json()["result"]
    assert default_result["group_by"] == "status_code"
    assert {row["name"]: row["error_count"] for row in default_result["breakdown"]} == {
        "429": 4,
        "503": 1,
    }

    response = auth_client.get(ERRORS_URL, {**window, "group_by": "error_category"})
    assert response.status_code == status.HTTP_200_OK, response.content
    result = response.json()["result"]
    assert result["group_by"] == "error_category"
    assert result["total_requests"] == 6
    assert result["total_errors"] == 5
    assert len(result["breakdown"]) == 4
    # Analytics may label the NULL group with its existing fallback, "unknown".
    assert {
        None if row["name"] == "unknown" else row["name"]: row["error_count"]
        for row in result["breakdown"]
    } == {"budget": 2, "rate_limit": 1, "provider": 1, None: 1}


def test_provider_health_counts_its_429_but_not_gateway_refusals(
    organization, auth_client, gateway_key, logged_at, openai, gateway
):
    provider_calls = [
        _failure("req-health-provider", logged_at, "provider"),
        *[
            v1_entry(f"req-health-ok-{i}", timestamp=logged_at.isoformat())
            for i in range(10)
        ],
    ]
    assert ingest_request_logs(provider_calls) == len(provider_calls)
    baseline = _openai(auth_client)
    assert baseline["recent_failures"] == 1
    assert baseline["error_rate"] == 9.09

    assert (
        ingest_request_logs(
            [
                _failure("req-health-budget", logged_at, "budget"),
                _failure("req-health-rate", logged_at, "rate_limit"),
            ]
        )
        == 2
    )
    event_id = "tc-health-denied"
    ingest_request_logs(
        [
            tool_call_entry(
                organization,
                event_id=event_id,
                tool_call_id=event_id,
                started_at=logged_at.isoformat(),
                outcome="denied",
                is_error=True,
                dispatched=False,
                error_code="tool_denied",
                denied_by="policy",
            )
        ]
    )
    # Only MCP ingestion can produce a denied row. Attribute that projection to
    # the provider under test so its name cannot hide a missing category filter.
    denied_rows = AgentccRequestLog.no_workspace_objects.filter(
        organization=organization, request_id=f"mcp_{event_id}"
    ).update(provider=openai.provider_name)

    row = _openai(auth_client)
    expected = {
        "recent_calls": 11,
        "recent_failures": 1,
        "request_count": 11,
        "error_rate": 9.09,
        "status": "healthy",
    }
    assert {field: row[field] for field in expected} == expected
    assert denied_rows == 1, "expected the MCP denial projection to exercise the filter"
