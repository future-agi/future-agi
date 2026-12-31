"""The parameters the gateway console sends to Logs and Analytics are applied.

A parameter the API does not know is ignored, so the console would show rows
that do not match it. The rows here are stored as ingestion stores them: the
billing mode is stamped in ``metadata``, and only a refused MCP tool call has
an ``error_category`` there (mcp_tool_call_ingestion._project_denials).
"""

import csv
import io
import json

import pytest
from django.utils import timezone

from agentcc.models import AgentccRequestLog

pytestmark = [pytest.mark.integration, pytest.mark.api]


@pytest.fixture
def logs(organization, workspace):
    now = timezone.now()
    for request_id, fields in {
        "managed": {
            "provider": "openrouter",
            "model": "gpt-4o",
            "status_code": 200,
            "metadata": {"billing_mode": "managed"},
        },
        "own-key": {
            "provider": "openrouter",
            "model": "gpt-4o",
            "status_code": 502,
            "is_error": True,
            "error_message": "upstream failed",
            "metadata": {"billing_mode": "byok"},
        },
        "older": {
            "provider": "openai",
            "model": "gpt-4o",
            "status_code": 200,
            "metadata": {},
        },
        "mcp_evt-1": {
            "provider": "mcp",
            "is_error": True,
            "error_message": "tool_denied",
            "metadata": {
                "mcp_tool": "github.create_issue",
                "denied_by": "policy",
                "request_kind": "mcp_tool_call",
                "error_code": "tool_denied",
                "error_source": "gateway",
                "error_category": "denied",
            },
        },
    }.items():
        AgentccRequestLog.objects.create(
            organization=organization,
            workspace=workspace,
            request_id=request_id,
            started_at=now,
            latency_ms=100,
            **fields,
        )


def _listed(client, path, **params):
    response = client.get(f"/agentcc/request-logs/{path}", params)
    assert response.status_code == 200, response.content
    return {row["request_id"] for row in response.json()["results"]}


def test_error_category_lists_only_the_refused_tool_calls(auth_client, logs):
    assert _listed(auth_client, "", error_category="denied") == {"mcp_evt-1"}
    assert _listed(auth_client, "search/", q="mcp", error_category="denied") == {
        "mcp_evt-1"
    }
    assert not _listed(auth_client, "search/", q="gpt-4o", error_category="denied")


def test_error_category_applies_to_the_export(auth_client, logs):
    response = auth_client.get(
        "/agentcc/request-logs/export/",
        {"export_format": "csv", "error_category": "denied"},
    )
    assert response.status_code == 200
    body = b"".join(response.streaming_content).decode()
    rows = list(csv.DictReader(io.StringIO(body)))
    assert [row["request_id"] for row in rows] == ["mcp_evt-1"]


@pytest.mark.parametrize(
    ("provider", "expected"),
    [
        ("Future AGI", {"managed"}),
        ("future agi,openai", {"managed", "older"}),
        ("openrouter", {"managed", "own-key"}),
    ],
)
def test_provider_takes_the_name_a_managed_call_is_shown_with(
    auth_client, logs, provider, expected
):
    assert _listed(auth_client, "", provider=provider) == expected


@pytest.mark.parametrize("export_format", ["csv", "json"])
def test_export_with_max_rows_returns_the_first_rows_of_a_larger_result(
    auth_client, logs, monkeypatch, export_format
):
    monkeypatch.setattr("agentcc.views.request_log.MAX_EXPORT_ROWS", 3)
    params = {"export_format": export_format, "ordering": "-status_code"}

    refused = auth_client.get("/agentcc/request-logs/export/", params)
    assert refused.status_code == 400

    # Never more than the server's own cap, whatever is asked.
    for asked, sent in ((2, 2), (100, 3)):
        response = auth_client.get(
            "/agentcc/request-logs/export/", {**params, "max_rows": asked}
        )
        assert response.status_code == 200, response.content
        body = b"".join(response.streaming_content).decode()
        if export_format == "csv":
            rows = list(csv.DictReader(io.StringIO(body)))
        else:
            rows = json.loads(body)
        assert len(rows) == sent
        assert rows[0]["request_id"] == "own-key"


def _analytics(client, path):
    response = client.get(f"/agentcc/analytics/{path}/?group_by=billing_mode")
    assert response.status_code == 200, response.content
    result = response.json()["result"]
    assert result["group_by"] == "billing_mode"
    return result


def test_usage_cost_and_errors_group_by_billing_mode(auth_client, logs):
    usage = _analytics(auth_client, "usage-timeseries")
    assert {
        name: sum(point["request_count"] for point in points)
        for name, points in usage["groups"].items()
    } == {"Future AGI credits": 1, "Own key": 1, "unknown": 2}

    cost = _analytics(auth_client, "cost-breakdown")
    assert {row["name"]: row["request_count"] for row in cost["breakdown"]} == {
        "Future AGI credits": 1,
        "Own key": 1,
        "unknown": 2,
    }

    errors = _analytics(auth_client, "error-breakdown")
    breakdown = {row["name"]: row for row in errors["breakdown"]}
    assert set(breakdown) == {"Own key", "unknown"}
    assert breakdown["Own key"]["sample_error_message"] == "upstream failed"
