"""Analytics per-model breakdowns label refused MCP tool calls clearly.

Refused MCP tool calls are projected into ``AgentccRequestLog`` with
``provider="mcp"``, ``error_category="denied"``, and an empty ``model``
(``mcp_tool_call_ingestion._project_denials``). The overview's active-model
count already excludes them; per-model breakdowns and model comparison must
group them under ``"Refused tool calls"`` rather than an empty string or
``"unknown"``.
"""

from datetime import timedelta
from decimal import Decimal

import pytest
from django.utils import timezone
from rest_framework import status

from agentcc.models import AgentccAPIKey, AgentccRequestLog
from agentcc.services.log_ingestion import ingest_request_logs
from agentcc.tests.test_enforcement_denied_rows import denied_entry
from agentcc.tests.test_mcp_tool_call_ingestion import GOLDEN_KEY_ID

pytestmark = [pytest.mark.django_db, pytest.mark.integration, pytest.mark.api]

REFUSED_LABEL = "Refused tool calls"


def _result(response):
    assert response.status_code == status.HTTP_200_OK, response.content
    return response.json()["result"]


def _denied_log(organization, workspace, request_id, started_at, **overrides):
    fields = {
        "model": "",
        "provider": "mcp",
        "status_code": 0,
        "latency_ms": 3,
        "cost": Decimal("0"),
        "input_tokens": 0,
        "output_tokens": 0,
        "total_tokens": 0,
        "is_error": True,
        "error_code": "tool_denied",
        "error_source": "gateway",
        "error_category": "denied",
        "error_message": "",
        "started_at": started_at,
        "metadata": {
            "mcp_tool_call_id": request_id,
            "mcp_tool": "support-tools__lookup_order",
            "mcp_server_id": "support-tools",
            "denied_by": "policy",
            "request_kind": "mcp_tool_call",
        },
    }
    fields.update(overrides)
    return AgentccRequestLog.objects.create(
        organization=organization,
        workspace=workspace,
        request_id=request_id,
        **fields,
    )


@pytest.fixture
def analytics_with_refused_tool_calls(organization, workspace):
    """Two gpt-4o calls (one error) and two projected refused MCP tool calls."""
    started_at = timezone.now() - timedelta(minutes=10)
    logs = [
        AgentccRequestLog.objects.create(
            organization=organization,
            workspace=workspace,
            request_id="model-ok-1",
            model="gpt-4o",
            provider="openai",
            status_code=200,
            latency_ms=200,
            cost=Decimal("0.004000"),
            input_tokens=100,
            output_tokens=100,
            total_tokens=200,
            is_error=False,
            started_at=started_at,
        ),
        AgentccRequestLog.objects.create(
            organization=organization,
            workspace=workspace,
            request_id="model-err-1",
            model="gpt-4o",
            provider="openai",
            status_code=500,
            latency_ms=400,
            cost=Decimal("0.000000"),
            input_tokens=0,
            output_tokens=0,
            total_tokens=0,
            is_error=True,
            error_message="upstream timeout",
            started_at=started_at,
        ),
        _denied_log(organization, workspace, "mcp_denied_1", started_at),
        _denied_log(organization, workspace, "mcp_denied_2", started_at),
    ]
    return logs


class TestAnalyticsRefusedToolCalls:
    """Consistent 'Refused tool calls' labeling across per-model analytics."""

    def test_model_comparison_labels_refused_tool_calls(
        self, auth_client, analytics_with_refused_tool_calls
    ):
        result = _result(auth_client.get("/agentcc/analytics/model-comparison/"))
        rows = {row["model"]: row for row in result["models"]}

        assert set(rows) == {"gpt-4o", REFUSED_LABEL}
        refused = rows[REFUSED_LABEL]
        assert refused["provider"] == "mcp"
        assert refused["request_count"] == 2
        assert refused["error_count"] == 2
        assert refused["error_rate"] == 100.0
        assert refused["total_tokens"] == 0
        assert Decimal(refused["total_cost"]) == Decimal("0")

        filtered_refused = _result(
            auth_client.get(
                "/agentcc/analytics/model-comparison/",
                {"models": REFUSED_LABEL},
            )
        )
        assert [row["model"] for row in filtered_refused["models"]] == [REFUSED_LABEL]

        filtered_model = _result(
            auth_client.get(
                "/agentcc/analytics/model-comparison/",
                {"models": "gpt-4o"},
            )
        )
        assert [row["model"] for row in filtered_model["models"]] == ["gpt-4o"]

    def test_model_comparison_grouped_by_mode_labels_refused_tool_calls(
        self, auth_client, analytics_with_refused_tool_calls
    ):
        result = _result(
            auth_client.get(
                "/agentcc/analytics/model-comparison/?group_by=billing_mode"
            )
        )
        rows = {(row["model"], row["billing_mode"]): row for row in result["models"]}

        assert set(rows) == {("gpt-4o", None), (REFUSED_LABEL, None)}
        assert rows[(REFUSED_LABEL, None)]["provider"] == "mcp"
        assert rows[(REFUSED_LABEL, None)]["request_count"] == 2

    def test_error_breakdown_by_model_labels_refused_tool_calls(
        self, auth_client, analytics_with_refused_tool_calls
    ):
        result = _result(
            auth_client.get("/agentcc/analytics/error-breakdown/?group_by=model")
        )
        rows = {row["name"]: row for row in result["breakdown"]}

        assert set(rows) == {REFUSED_LABEL, "gpt-4o"}
        assert rows[REFUSED_LABEL]["error_count"] == 2
        assert rows[REFUSED_LABEL]["sample_error_message"] == ""
        assert rows["gpt-4o"]["error_count"] == 1
        assert rows["gpt-4o"]["sample_error_message"] == "upstream timeout"

    def test_spend_breakdown_by_model_labels_refused_tool_calls(
        self, auth_client, analytics_with_refused_tool_calls
    ):
        result = _result(
            auth_client.get("/agentcc/analytics/cost-breakdown/?group_by=model")
        )
        rows = {row["name"]: row for row in result["breakdown"]}

        assert set(rows) == {"gpt-4o", REFUSED_LABEL}
        assert rows[REFUSED_LABEL]["request_count"] == 2
        assert Decimal(rows[REFUSED_LABEL]["total_cost"]) == Decimal("0")
        assert rows[REFUSED_LABEL]["unpriced_requests"] == 0

    def test_usage_timeseries_by_model_labels_refused_tool_calls(
        self, auth_client, analytics_with_refused_tool_calls
    ):
        result = _result(
            auth_client.get("/agentcc/analytics/usage-timeseries/?group_by=model")
        )
        totals = {
            name: sum(point["request_count"] for point in points)
            for name, points in result["groups"].items()
        }

        assert totals == {"gpt-4o": 2, REFUSED_LABEL: 2}

    def test_empty_non_mcp_model_stays_unknown_and_separate(
        self, auth_client, organization, workspace, analytics_with_refused_tool_calls
    ):
        started_at = timezone.now() - timedelta(minutes=10)
        AgentccRequestLog.objects.create(
            organization=organization,
            workspace=workspace,
            request_id="non-mcp-empty-model",
            model="",
            provider="openai",
            status_code=500,
            latency_ms=50,
            cost=Decimal("0"),
            is_error=True,
            error_category=None,
            error_message="no model sent",
            started_at=started_at,
        )

        comparison = _result(auth_client.get("/agentcc/analytics/model-comparison/"))
        comp_counts = {row["model"]: row["request_count"] for row in comparison["models"]}
        assert comp_counts == {"gpt-4o": 2, REFUSED_LABEL: 2, "unknown": 1}

        errors = _result(
            auth_client.get("/agentcc/analytics/error-breakdown/?group_by=model")
        )
        err_counts = {row["name"]: row["error_count"] for row in errors["breakdown"]}
        assert err_counts == {REFUSED_LABEL: 2, "gpt-4o": 1, "unknown": 1}

        spend = _result(
            auth_client.get("/agentcc/analytics/cost-breakdown/?group_by=model")
        )
        spend_counts = {row["name"]: row["request_count"] for row in spend["breakdown"]}
        assert spend_counts == {"gpt-4o": 2, REFUSED_LABEL: 2, "unknown": 1}

        usage = _result(
            auth_client.get("/agentcc/analytics/usage-timeseries/?group_by=model")
        )
        usage_counts = {
            name: sum(point["request_count"] for point in points)
            for name, points in usage["groups"].items()
        }
        assert usage_counts == {"gpt-4o": 2, REFUSED_LABEL: 2, "unknown": 1}

    def test_provider_mcp_without_category_and_denied_category_both_label_refused(
        self, auth_client, organization, workspace
    ):
        started_at = timezone.now() - timedelta(minutes=10)
        _denied_log(
            organization,
            workspace,
            "mcp_legacy_no_category",
            started_at,
            provider="mcp",
            error_category=None,
        )
        _denied_log(
            organization,
            workspace,
            "denied_other_provider",
            started_at,
            provider="gateway",
            error_category="denied",
        )

        comparison = _result(auth_client.get("/agentcc/analytics/model-comparison/"))
        assert {row["model"]: row["request_count"] for row in comparison["models"]} == {
            REFUSED_LABEL: 2
        }

        errors = _result(
            auth_client.get("/agentcc/analytics/error-breakdown/?group_by=model")
        )
        assert {row["name"]: row["error_count"] for row in errors["breakdown"]} == {
            REFUSED_LABEL: 2
        }

        spend = _result(
            auth_client.get("/agentcc/analytics/cost-breakdown/?group_by=model")
        )
        assert {row["name"]: row["request_count"] for row in spend["breakdown"]} == {
            REFUSED_LABEL: 2
        }

        usage = _result(
            auth_client.get("/agentcc/analytics/usage-timeseries/?group_by=model")
        )
        assert {
            name: sum(point["request_count"] for point in points)
            for name, points in usage["groups"].items()
        } == {REFUSED_LABEL: 2}

    def test_projected_denials_from_mcp_ingestion_appear_as_refused_tool_calls(
        self, auth_client, organization, workspace
    ):
        started_at = timezone.now() - timedelta(minutes=5)
        AgentccAPIKey.objects.create(
            gateway_key_id=GOLDEN_KEY_ID,
            name="golden-key",
            organization=organization,
        )
        AgentccRequestLog.objects.create(
            organization=organization,
            workspace=workspace,
            request_id="real-model-1",
            model="gpt-4o",
            provider="openai",
            status_code=200,
            latency_ms=100,
            cost=Decimal("0.002000"),
            total_tokens=100,
            started_at=started_at,
        )
        ingest_request_logs(
            [
                denied_entry(
                    organization,
                    "tc-analytics-denied",
                    started_at=started_at.isoformat(),
                )
            ]
        )

        overview = _result(auth_client.get("/agentcc/analytics/overview/"))
        assert overview["total_requests"]["value"] == 2
        assert overview["active_models"]["value"] == 1

        comparison = _result(auth_client.get("/agentcc/analytics/model-comparison/"))
        assert {row["model"]: row["request_count"] for row in comparison["models"]} == {
            "gpt-4o": 1,
            REFUSED_LABEL: 1,
        }

        errors = _result(
            auth_client.get("/agentcc/analytics/error-breakdown/?group_by=model")
        )
        assert {row["name"]: row["error_count"] for row in errors["breakdown"]} == {
            REFUSED_LABEL: 1
        }

        spend = _result(
            auth_client.get("/agentcc/analytics/cost-breakdown/?group_by=model")
        )
        assert {row["name"]: row["request_count"] for row in spend["breakdown"]} == {
            "gpt-4o": 1,
            REFUSED_LABEL: 1,
        }

        usage = _result(
            auth_client.get("/agentcc/analytics/usage-timeseries/?group_by=model")
        )
        assert {
            name: sum(point["request_count"] for point in points)
            for name, points in usage["groups"].items()
        } == {"gpt-4o": 1, REFUSED_LABEL: 1}
