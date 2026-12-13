"""Call type categorical/text filters match the serializer's derived call_type."""

import json

import pytest

from simulate.models import CallExecution, RunTest, Scenarios, TestExecution
from simulate.serializers.test_execution import (
    CallExecutionDetailSerializer,
    ExecutionDetailQuerySerializer,
)
from simulate.utils.test_execution_utils import TestExecutionUtils

pytestmark = pytest.mark.django_db


@pytest.fixture
def seeded_execution(organization, workspace):
    """One execution with Inbound (explicit, default, null-metadata) and Outbound."""
    run_test = RunTest.objects.create(
        name="Call type filter regression",
        organization=organization,
        workspace=workspace,
    )
    execution = TestExecution.objects.create(
        run_test=run_test,
        status=TestExecution.ExecutionStatus.COMPLETED,
        total_scenarios=5,
        total_calls=5,
        completed_calls=5,
    )
    scenario = Scenarios.objects.create(
        name="Call type scenario",
        source="test",
        scenario_type=Scenarios.ScenarioTypes.DATASET,
        organization=organization,
        workspace=workspace,
    )
    rows = [
        # Explicit inbound direction, NULL legacy call_type column (standard modern row)
        {"call_type": None, "call_metadata": {"call_direction": "inbound"}},
        # Empty metadata dict -> serializer defaults to "Inbound"
        {"call_type": None, "call_metadata": {}},
        # Null call_direction in metadata -> serializer defaults to "Inbound"
        {"call_type": None, "call_metadata": {"call_direction": None}},
        # Legacy call_type disagrees with call_metadata -> metadata wins ("Inbound")
        {
            "call_type": "outboundPhoneCall",
            "call_metadata": {"call_direction": "inbound"},
        },
        # Explicit outbound direction, NULL legacy call_type column
        {"call_type": None, "call_metadata": {"call_direction": "outbound"}},
    ]
    calls = CallExecution.objects.bulk_create(
        [
            CallExecution(
                test_execution=execution,
                scenario=scenario,
                status=CallExecution.CallStatus.COMPLETED,
                **values,
            )
            for values in rows
        ]
    )
    inbound_ids = {call.id for call in calls[:4]}
    outbound_ids = {calls[4].id}
    return execution, calls, inbound_ids, outbound_ids


def _filter_ids(execution, column_id, filter_type, op, value):
    serializer = ExecutionDetailQuerySerializer(
        data={
            "filters": json.dumps(
                [
                    {
                        "column_id": column_id,
                        "filter_config": {
                            "filter_type": filter_type,
                            "filter_op": op,
                            "filter_value": value,
                        },
                    }
                ]
            )
        }
    )
    assert serializer.is_valid(), serializer.errors
    errors: list[str] = []
    queryset = CallExecution.objects.filter(test_execution=execution)
    result = TestExecutionUtils()._apply_filters(
        queryset, serializer.validated_data["filters"], errors, {}
    )
    assert errors == []
    return set(result.values_list("id", flat=True))


@pytest.mark.parametrize("column_id", ["call_type", "callType"])
@pytest.mark.parametrize("filter_type", ["categorical", "text", "string"])
@pytest.mark.parametrize(
    "raw_value", ["inbound", "Inbound", "INBOUND", "inboundPhoneCall"]
)
def test_call_type_equals_inbound_matches_all_derived_inbound_rows(
    seeded_execution, column_id, filter_type, raw_value
):
    execution, calls, inbound_ids, _ = seeded_execution

    matched = _filter_ids(execution, column_id, filter_type, "equals", raw_value)

    assert matched == inbound_ids
    serializer = CallExecutionDetailSerializer()
    assert {c.id for c in calls if serializer.get_call_type(c) == "Inbound"} == matched


@pytest.mark.parametrize("column_id", ["call_type", "callType"])
@pytest.mark.parametrize(
    "raw_value", ["outbound", "Outbound", "OUTBOUND", "outboundPhoneCall"]
)
def test_call_type_equals_outbound_matches_only_derived_outbound_rows(
    seeded_execution, column_id, raw_value
):
    execution, calls, _, outbound_ids = seeded_execution

    matched = _filter_ids(execution, column_id, "categorical", "equals", raw_value)

    assert matched == outbound_ids
    serializer = CallExecutionDetailSerializer()
    assert {c.id for c in calls if serializer.get_call_type(c) == "Outbound"} == matched


def test_call_type_supports_not_equals_in_not_in_and_contains(seeded_execution):
    execution, _, inbound_ids, outbound_ids = seeded_execution

    def match(op, value, filter_type="categorical"):
        return _filter_ids(execution, "call_type", filter_type, op, value)

    assert match("not_equals", "inbound") == outbound_ids
    assert match("not_equals", "Outbound") == inbound_ids
    assert match("in", ["inbound"]) == inbound_ids
    assert match("in", ["Outbound"]) == outbound_ids
    assert match("in", ["inbound", "outbound"]) == inbound_ids | outbound_ids
    assert match("not_in", ["outbound"]) == inbound_ids
    assert match("contains", "out", filter_type="text") == outbound_ids
    assert match("not_contains", "out", filter_type="text") == inbound_ids
    assert match("equals", "unknown") == set()


@pytest.mark.parametrize(
    ("filter_value", "expected_call_type", "expected_count"),
    [
        ("inbound", "Inbound", 4),
        ("Inbound", "Inbound", 4),
        ("outbound", "Outbound", 1),
        ("Outbound", "Outbound", 1),
    ],
)
def test_test_execution_detail_endpoint_filters_by_call_type(
    auth_client, seeded_execution, filter_value, expected_call_type, expected_count
):
    execution, _, _, _ = seeded_execution
    filters_param = json.dumps(
        [
            {
                "column_id": "call_type",
                "filter_config": {
                    "filter_type": "categorical",
                    "filter_op": "equals",
                    "filter_value": filter_value,
                },
            }
        ]
    )

    response = auth_client.get(
        f"/simulate/test-executions/{execution.id}/",
        {"filters": filters_param},
    )

    assert response.status_code == 200, response.data
    assert response.data["count"] == expected_count
    results = response.data["results"]
    assert len(results) == expected_count
    assert all(row["call_type"] == expected_call_type for row in results)
