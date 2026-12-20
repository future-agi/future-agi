"""Unit tests for consolidated JSON-array query param parsing across simulate serializers."""

from __future__ import annotations

import json
import uuid

import pytest
from rest_framework import serializers

from simulate.serializers.requests.query_params import (
    MAX_JSON_ARRAY_QUERY_ITEMS,
    parse_json_array_query_param,
    parse_uuid_query_item,
)
from simulate.serializers.requests.run_test_evals import (
    EvalSummaryComparisonFilterSerializer,
)
from simulate.serializers.requests.scenarios import (
    ScenarioMultiDatasetFilterSerializer,
)


@pytest.mark.unit
def test_parse_json_array_query_param_validates_uuids_and_enforces_cap() -> None:
    u1, u2 = uuid.uuid4(), uuid.uuid4()
    parsed = parse_json_array_query_param(
        json.dumps([str(u1), str(u2)]),
        item_validator=parse_uuid_query_item,
    )
    assert parsed == [u1, u2]

    over_cap = [str(uuid.uuid4()) for _ in range(MAX_JSON_ARRAY_QUERY_ITEMS + 1)]
    with pytest.raises(serializers.ValidationError, match="more than 100"):
        parse_json_array_query_param(
            json.dumps(over_cap),
            item_validator=parse_uuid_query_item,
        )


@pytest.mark.unit
def test_scenario_multi_dataset_filter_serializer_enforces_cap_and_allows_empty() -> (
    None
):
    ser_empty = ScenarioMultiDatasetFilterSerializer(data={"scenarios": "[]"})
    assert ser_empty.is_valid(), ser_empty.errors
    assert ser_empty.validated_data["scenarios"] == []

    over_cap = [str(uuid.uuid4()) for _ in range(MAX_JSON_ARRAY_QUERY_ITEMS + 1)]
    ser_over = ScenarioMultiDatasetFilterSerializer(
        data={"scenarios": json.dumps(over_cap)}
    )
    assert not ser_over.is_valid()
    assert "100" in str(ser_over.errors["scenarios"])


@pytest.mark.unit
def test_scenario_multi_dataset_filter_serializer_rejects_invalid_uuid_and_non_array() -> (
    None
):
    ser_bad_json = ScenarioMultiDatasetFilterSerializer(data={"scenarios": "{bad"})
    assert not ser_bad_json.is_valid()
    assert (
        ser_bad_json.errors["scenarios"][0]
        == "Must be a valid JSON array of scenario UUIDs."
    )

    ser_not_list = ScenarioMultiDatasetFilterSerializer(data={"scenarios": "{}"})
    assert not ser_not_list.is_valid()
    assert ser_not_list.errors["scenarios"][0] == "Must be a JSON array."

    ser_bad_uuid = ScenarioMultiDatasetFilterSerializer(
        data={"scenarios": '["not-a-uuid"]'}
    )
    assert not ser_bad_uuid.is_valid()
    assert ser_bad_uuid.errors["scenarios"][0] == "Invalid UUID: not-a-uuid"


@pytest.mark.unit
def test_eval_summary_comparison_filter_serializer_preserves_error_messages_and_rejects_empty() -> (
    None
):
    ser_bad_json = EvalSummaryComparisonFilterSerializer(data={"execution_ids": "{bad"})
    assert not ser_bad_json.is_valid()
    assert ser_bad_json.errors["execution_ids"][0] == "execution_ids must be valid JSON"

    ser_not_list = EvalSummaryComparisonFilterSerializer(data={"execution_ids": "{}"})
    assert not ser_not_list.is_valid()
    assert (
        ser_not_list.errors["execution_ids"][0] == "execution_ids must be a JSON array"
    )

    ser_empty = EvalSummaryComparisonFilterSerializer(data={"execution_ids": "[]"})
    assert not ser_empty.is_valid()
    assert ser_empty.errors["execution_ids"][0] == "execution_ids list is required"


@pytest.mark.unit
def test_eval_summary_comparison_filter_serializer_validates_uuids_and_enforces_cap() -> (
    None
):
    ser_bad_uuid = EvalSummaryComparisonFilterSerializer(
        data={"execution_ids": '["not-a-uuid"]'}
    )
    assert not ser_bad_uuid.is_valid()
    assert "Invalid UUID" in str(ser_bad_uuid.errors["execution_ids"])

    over_cap = [str(uuid.uuid4()) for _ in range(MAX_JSON_ARRAY_QUERY_ITEMS + 1)]
    ser_over = EvalSummaryComparisonFilterSerializer(
        data={"execution_ids": json.dumps(over_cap)}
    )
    assert not ser_over.is_valid()
    assert "100" in str(ser_over.errors["execution_ids"])


@pytest.mark.unit
def test_eval_summary_comparison_filter_serializer_returns_canonical_uuid_strings() -> (
    None
):
    u1, u2 = uuid.uuid4(), uuid.uuid4()
    ser = EvalSummaryComparisonFilterSerializer(
        data={"execution_ids": json.dumps([str(u1).upper(), str(u2)])}
    )
    assert ser.is_valid(), ser.errors
    assert ser.validated_data["execution_ids"] == [str(u1), str(u2)]
