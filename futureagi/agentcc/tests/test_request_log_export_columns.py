"""The Logs export holds every column the Logs table can show."""

import csv
import io
import json
from datetime import timedelta

import pytest
from django.utils import timezone
from rest_framework import status

from accounts.models.organization import Organization
from accounts.models.user import OrgApiKey
from agentcc.models import AgentccCustomPropertySchema, AgentccRequestLog
from agentcc.services.export import CSV_COLUMNS

pytestmark = [pytest.mark.django_db, pytest.mark.integration, pytest.mark.api]

# The file's first columns, in the order a reader by position relies on.
FIRST_COLUMNS = [
    "started_at",
    "request_id",
    "model",
    "provider",
    "status_code",
    "latency_ms",
    "input_tokens",
    "output_tokens",
    "total_tokens",
    "cost",
    "cost_source",
    "is_error",
    "error_message",
    "cache_hit",
    "fallback_used",
    "guardrail_triggered",
    "user_id",
    "session_id",
    "routing_strategy",
]


def _export(client, export_format):
    response = client.get(
        f"/agentcc/request-logs/export/?export_format={export_format}"
        "&ordering=-started_at"
    )
    assert response.status_code == status.HTTP_200_OK
    return b"".join(response.streaming_content).decode()


def _csv_rows(client):
    return list(csv.DictReader(io.StringIO(_export(client, "csv"))))


def _json_rows(client):
    return json.loads(_export(client, "json"))


@pytest.fixture
def logs(organization, workspace):
    now = timezone.now()
    AgentccRequestLog.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        request_id="req-agent",
        started_at=now,
        status_code=200,
        api_key_id="key_support",
        agent_id="support-bot",
        agent_step="plan",
        agent_run_id="run-7",
        generation_id="gen-agent",
        attempt_count=2,
        metadata={
            "application": "checkout",
            "service": "refunds",
            "auth_key_name": "support key",
            "team": "growth",
            "seats": {"used": 3},
            "undeclared": "stays out",
        },
    )
    AgentccRequestLog.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        request_id="req-plain",
        started_at=now - timedelta(minutes=1),
        status_code=200,
        metadata={},
    )


@pytest.fixture
def custom_properties(organization):
    for name in ("team", "seats", "application"):
        AgentccCustomPropertySchema.no_workspace_objects.create(
            organization=organization, name=name
        )
    foreign = Organization.objects.create(name="Export columns foreign org")
    AgentccCustomPropertySchema.no_workspace_objects.create(
        organization=foreign, name="foreign_property"
    )


def test_csv_holds_the_agent_the_key_and_the_custom_properties(
    auth_client, logs, custom_properties
):
    agent_row, plain_row = _csv_rows(auth_client)

    wanted = {
        "request_id": "req-agent",
        "application": "checkout",
        "service": "refunds",
        "agent_id": "support-bot",
        "agent_step": "plan",
        "agent_run_id": "run-7",
        "api_key_id": "key_support",
        "api_key_name": "support key",
        "attempt_count": "2",
        "metadata.seats": '{"used": 3}',
        "metadata.team": "growth",
    }
    assert {name: agent_row[name] for name in wanted} == wanted
    empty = ("application", "agent_id", "agent_run_id", "api_key_name", "metadata.team")
    assert {name: plain_row[name] for name in empty} == dict.fromkeys(empty, "")


def test_csv_keeps_its_first_columns_and_adds_only_declared_properties(
    auth_client, logs, custom_properties
):
    header = next(csv.reader(io.StringIO(_export(auth_client, "csv"))))

    assert header[: len(FIRST_COLUMNS)] == FIRST_COLUMNS
    assert header == [*CSV_COLUMNS, "metadata.seats", "metadata.team"]
    assert "stays out" not in _export(auth_client, "csv")


def test_json_holds_the_agent_the_key_and_the_custom_properties(
    auth_client, logs, custom_properties
):
    agent_row, plain_row = _json_rows(auth_client)

    wanted = {
        "request_id": "req-agent",
        "application": "checkout",
        "agent_id": "support-bot",
        "agent_step": "plan",
        "agent_run_id": "run-7",
        "api_key_name": "support key",
        "attempt_count": 2,
        "metadata": {"seats": {"used": 3}, "team": "growth"},
    }
    assert {name: agent_row[name] for name in wanted} == wanted
    assert plain_row["agent_id"] is None
    assert plain_row["metadata"] == {"seats": None, "team": None}


def test_export_without_custom_properties(auth_client, logs):
    header = next(csv.reader(io.StringIO(_export(auth_client, "csv"))))

    assert header == CSV_COLUMNS
    assert _json_rows(auth_client)[0]["metadata"] == {}


def test_a_formula_in_a_custom_property_is_not_run_by_a_spreadsheet(
    auth_client, organization, workspace, custom_properties
):
    AgentccRequestLog.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        request_id="req-formula",
        started_at=timezone.now(),
        metadata={"team": "=1+1", "auth_key_name": "@SUM(1)"},
    )

    (row,) = _csv_rows(auth_client)

    assert row["metadata.team"] == "'=1+1"
    assert row["api_key_name"] == "'@SUM(1)"


def test_plain_text_and_values_for_an_api_key_are_written_as_they_are(
    auth_client, api_client, organization, workspace, user, custom_properties
):
    AgentccRequestLog.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        request_id="req-exact",
        started_at=timezone.now(),
        model="@cf/meta/llama-3.1-8b",
        user_id="+14155550100",
        metadata={"team": "=1+1"},
    )
    OrgApiKey.objects.create(
        organization=organization,
        user=user,
        type="user",
        name="Export script",
        api_key="log-export-key",
        secret_key="log-export-secret",
    )
    api_client.credentials(
        HTTP_X_API_KEY="log-export-key", HTTP_X_SECRET_KEY="log-export-secret"
    )

    (browser_row,) = _csv_rows(auth_client)
    (key_row,) = _csv_rows(api_client)

    for row in (browser_row, key_row):
        assert row["model"] == "@cf/meta/llama-3.1-8b"
        assert row["user_id"] == "+14155550100"
    assert browser_row["metadata.team"] == "'=1+1"
    assert key_row["metadata.team"] == "=1+1"


def test_a_refused_tool_call_names_the_tool_and_who_refused_it(
    auth_client, organization, workspace
):
    AgentccRequestLog.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        request_id="req-refused",
        started_at=timezone.now(),
        provider="mcp",
        error_message="tool_not_allowed",
        error_category="denied",
        metadata={"mcp_tool": "shop__delete_order", "denied_by": "key"},
    )
    wanted = {
        "error_category": "denied",
        "mcp_tool": "shop__delete_order",
        "denied_by": "key",
    }

    for (row,) in (_csv_rows(auth_client), _json_rows(auth_client)):
        assert {name: row[name] for name in wanted} == wanted


def _refused(client, organization, workspace, **fields):
    """The three columns of one stored row, in the CSV and in the JSON file."""
    AgentccRequestLog.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        request_id="req-refused",
        started_at=timezone.now(),
        **fields,
    )
    names = ("error_category", "mcp_tool", "denied_by")
    return [
        tuple(row[name] or None for name in names)
        for (row,) in (_csv_rows(client), _json_rows(client))
    ]


@pytest.mark.parametrize(
    "code,denied_by",
    [
        ("tool_call_blocked", "guardrail"),
        ("tool_result_blocked", "guardrail"),
        ("tool_denied", "policy"),
    ],
)
def test_a_call_that_a_guardrail_blocked_is_not_put_on_the_policy(
    auth_client, organization, workspace, code, denied_by
):
    """The gateway records "policy" for both."""
    rows = _refused(
        auth_client,
        organization,
        workspace,
        error_code=code,
        error_category="denied",
        metadata={"mcp_tool": "shop__delete_order", "denied_by": "policy"},
    )
    assert rows == [("denied", "shop__delete_order", denied_by)] * 2


def test_an_older_refused_call_has_its_category_from_the_metadata(
    auth_client, organization, workspace
):
    rows = _refused(
        auth_client,
        organization,
        workspace,
        metadata={
            "error_category": "denied",
            "mcp_tool": "shop__delete_order",
            "denied_by": "run_guard",
        },
    )
    assert rows == [("denied", "shop__delete_order", "run_guard")] * 2


def test_the_callers_own_metadata_does_not_read_as_a_refusal(
    auth_client, organization, workspace
):
    rows = _refused(
        auth_client,
        organization,
        workspace,
        status_code=200,
        metadata={"mcp_tool": "mine", "denied_by": "me"},
    )
    assert rows == [(None, None, None)] * 2


def test_attempts_are_empty_where_none_were_recorded(auth_client, logs):
    """The older row holds the column's default of 1, which counts nothing."""
    assert [row["attempt_count"] for row in _csv_rows(auth_client)] == ["2", ""]
    assert [row["attempt_count"] for row in _json_rows(auth_client)] == [2, None]


@pytest.mark.parametrize(
    "stored,written",
    [
        ("-5", "-5"),
        ("-0.250", "-0.250"),
        ("007", "007"),
        (-5, "-5"),
        ("-1e5", "-1e5"),
        ("-1.5E-07", "-1.5E-07"),
        ("-0.0000001", "-0.0000001"),
        ("-.5", "-.5"),
        ("-1e5+cmd", "'-1e5+cmd"),
        ("-1e99999", "-1e99999"),
        ("-5+cmd", "'-5+cmd"),
        ("=1+1", "'=1+1"),
        ("-٥", "'-٥"),
    ],
)
def test_a_negative_number_stays_a_number(
    auth_client, organization, workspace, stored, written
):
    AgentccCustomPropertySchema.no_workspace_objects.create(
        organization=organization,
        name="balance",
        property_type=AgentccCustomPropertySchema.TYPE_NUMBER,
    )
    AgentccRequestLog.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        request_id="req-number",
        started_at=timezone.now(),
        metadata={"balance": stored},
    )

    (row,) = _csv_rows(auth_client)
    assert row["metadata.balance"] == written
    (row,) = _json_rows(auth_client)
    assert row["metadata"]["balance"] == stored
