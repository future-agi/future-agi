"""Bounded latest-state coverage for structured span-attribute filters."""

from __future__ import annotations

from datetime import datetime

import pytest
from rest_framework import serializers

from tracer.serializers.filters import FilterListField
from tracer.services.trajectdb.query_builders.span_list import SpanListQueryBuilderV2

PROJECT_ID = "00000000-0000-4000-8000-000000000001"
START = datetime(2026, 1, 1)
END = datetime(2026, 2, 1)


def _time_filter() -> dict:
    return {
        "column_id": "created_at",
        "filter_config": {
            "filter_type": "datetime",
            "filter_op": "between",
            "filter_value": [START.isoformat(), END.isoformat()],
        },
    }


def _attribute_filter(
    key: str,
    *,
    filter_type: str,
    filter_op: str,
    filter_value: object | None = None,
) -> dict:
    config = {
        "col_type": "SPAN_ATTRIBUTE",
        "filter_type": filter_type,
        "filter_op": filter_op,
    }
    if filter_value is not None:
        config["filter_value"] = filter_value
    return {"column_id": key, "filter_config": config}


@pytest.mark.parametrize(
    "types,values,error",
    [
        (["string"], ["1", 1], "one-for-one"),
        (["number"], [True], "finite numbers"),
        (["boolean"], ["true"], "true or false"),
        (["array"], ["x"], "string, number, boolean"),
    ],
)
def test_serializer_rejects_invalid_typed_picker_provenance(
    types: list[str], values: list[object], error: str
) -> None:
    payload = _attribute_filter(
        "attempt", filter_type="text", filter_op="in", filter_value=values
    )
    payload["filter_config"]["attribute_value_types"] = types

    with pytest.raises(serializers.ValidationError, match=error):
        FilterListField().run_validation([payload])


@pytest.mark.parametrize("filter_type", ["array", "list", "json"])
def test_serializer_accepts_and_canonicalizes_proven_array_shapes(
    filter_type: str,
) -> None:
    validated = FilterListField().run_validation(
        [
            _attribute_filter(
                "customer.tags",
                filter_type=filter_type,
                filter_op="contains",
                filter_value=["vip", 3.5, True],
            )
        ]
    )

    assert validated[0]["filter_config"]["filter_type"] == "array"
    assert validated[0]["filter_config"]["filter_value"] == ["vip", 3.5, True]


@pytest.mark.parametrize("filter_type", ["json", "map", "object"])
def test_serializer_canonicalizes_flat_object_shapes_to_map(
    filter_type: str,
) -> None:
    value = {"tier": "vip", "attempt": 2, "accepted": True}

    validated = FilterListField().run_validation(
        [
            _attribute_filter(
                "customer.context",
                filter_type=filter_type,
                filter_op="contains",
                filter_value=value,
            )
        ]
    )

    config = validated[0]["filter_config"]
    assert config["filter_type"] == "map"
    # Canonical member ordering is deterministic and does not alter values.
    assert list(config["filter_value"]) == ["accepted", "attempt", "tier"]
    assert config["filter_value"] == value


@pytest.mark.parametrize(
    "filter_op", ["equals", "not_equals", "contains", "not_contains"]
)
def test_serializer_accepts_finite_map_value_operations(filter_op: str) -> None:
    validated = FilterListField().run_validation(
        [
            _attribute_filter(
                "customer.context",
                filter_type="map",
                filter_op=filter_op,
                filter_value={"tier": "vip"},
            )
        ]
    )

    assert validated[0]["filter_config"]["filter_type"] == "map"


@pytest.mark.parametrize("filter_op", ["is_null", "is_not_null"])
def test_serializer_accepts_explicit_map_existence_operations(filter_op: str) -> None:
    validated = FilterListField().run_validation(
        [
            _attribute_filter(
                "customer.context",
                filter_type="map",
                filter_op=filter_op,
            )
        ]
    )

    assert validated[0]["filter_config"]["filter_type"] == "map"


@pytest.mark.parametrize(
    "filter_value,error",
    [
        ({}, "non-empty object"),
        ({"nested": {"tier": "vip"}}, "Nested JSON map"),
        ({"nested": ["vip"]}, "Nested JSON map"),
        ({"nullable": None}, "non-null JSON scalars"),
        ({"score": float("inf")}, "valid JSON|finite"),
        ({"id": 1 << 64}, "Int64 or UInt64"),
        ({f"key-{index}": index for index in range(33)}, "at most 32"),
        ({"k" * 1_025: "value"}, "1024 UTF-8 byte limit"),
        ({f"{index}-" + "k" * 511: index for index in range(32)}, "16384"),
        ({"key": "v" * 4_097}, "4096 UTF-8 byte limit"),
        ({f"key-{index}": "v" * 4_096 for index in range(17)}, "65536"),
        ({"bad\u0000key": "value"}, "control characters"),
    ],
)
def test_serializer_rejects_nested_or_oversized_map_shapes(
    filter_value: object,
    error: str,
) -> None:
    with pytest.raises(serializers.ValidationError, match=error):
        FilterListField().run_validation(
            [
                _attribute_filter(
                    "customer.context",
                    filter_type="map",
                    filter_op="contains",
                    filter_value=filter_value,
                )
            ]
        )


def test_map_filter_type_is_scoped_to_span_attributes() -> None:
    payload = _attribute_filter(
        "context",
        filter_type="map",
        filter_op="equals",
        filter_value={"tier": "vip"},
    )
    payload["filter_config"]["col_type"] = "SYSTEM_METRIC"

    with pytest.raises(serializers.ValidationError, match="Unsupported filter_type"):
        FilterListField().run_validation([payload])


@pytest.mark.parametrize(
    "filter_op,filter_value,error",
    [
        ("equals", ["vip"], "Unsupported filter_op"),
        ("contains", "vip", "non-empty list"),
        ("contains", [], "non-empty list"),
        ("contains", [{"tier": "vip"}], "Nested JSON"),
        ("contains", [["vip"]], "Nested JSON"),
        ("contains", [None], "non-empty JSON scalars"),
        ("contains", [float("inf")], "valid JSON|finite"),
        ("contains", [1 << 64], "Int64 or UInt64"),
        ("contains", [-(1 << 63) - 1], "Int64 or UInt64"),
        ("contains", [str(index) for index in range(65)], "at most 64"),
        ("contains", ["x" * 4_097], "at most 4096"),
        ("contains", ["x" * 4_096] * 17, "65536"),
    ],
)
def test_serializer_fails_closed_for_unproven_array_shapes(
    filter_op: str,
    filter_value: object,
    error: str,
) -> None:
    with pytest.raises(serializers.ValidationError, match=error):
        FilterListField().run_validation(
            [
                _attribute_filter(
                    "customer.tags",
                    filter_type="json",
                    filter_op=filter_op,
                    filter_value=filter_value,
                )
            ]
        )


def test_v2_span_query_mixes_array_and_all_typed_maps_under_latest_identity() -> None:
    filters = [
        _time_filter(),
        _attribute_filter(
            "customer.tags",
            filter_type="array",
            filter_op="contains",
            filter_value=["vip"],
        ),
        _attribute_filter(
            "final_status",
            filter_type="text",
            filter_op="equals",
            filter_value="Rejected",
        ),
        _attribute_filter(
            "score",
            filter_type="number",
            filter_op="greater_than",
            filter_value=0.75,
        ),
        _attribute_filter(
            "reviewed",
            filter_type="boolean",
            filter_op="equals",
            filter_value=True,
        ),
    ]
    builder = SpanListQueryBuilderV2(project_id=PROJECT_ID, filters=filters)

    assert builder.supports_bounded_filter_scan() is True
    sql, params = builder.build_filter_match_query(["span-a"])

    assert "attributes_extra" in sql
    assert "span_attributes_raw" not in sql
    assert "attrs_string" in sql
    assert "attrs_number" in sql
    assert "attrs_bool" in sql
    assert "argMax(" in sql
    assert "_version" in sql
    assert "argMax(is_deleted, _version)" in sql
    assert "candidate_span_ids" in sql
    for literal in ("customer.tags", "vip", "final_status", "Rejected"):
        assert literal not in sql
    assert params["candidate_span_ids"] == ("span-a",)
    assert params["latest_filter_key_0"] == "customer.tags"
    assert params["latest_filter_json_0_string"] == ("vip",)
    assert params["latest_filter_key_1"] == "final_status"
    assert params["latest_filter_param_1"] == "rejected"


def test_v2_span_query_composes_map_array_typed_map_and_date_filters() -> None:
    filters = [
        _time_filter(),
        _attribute_filter(
            "customer.context",
            filter_type="map",
            filter_op="contains",
            filter_value={"tier": "vip", "attempt": 2},
        ),
        _attribute_filter(
            "customer.tags",
            filter_type="array",
            filter_op="contains",
            filter_value=["priority"],
        ),
        _attribute_filter(
            "final_status",
            filter_type="text",
            filter_op="equals",
            filter_value="Rejected",
        ),
    ]
    builder = SpanListQueryBuilderV2(project_id=PROJECT_ID, filters=filters)

    assert builder.supports_bounded_filter_scan() is True
    seed_sql, seed_params = builder.build_filter_seed_page(
        slice_start=START,
        slice_end=END,
        limit=50,
    )
    match_sql, params = builder.build_filter_match_query(["span-a"])

    assert "attributes_extra" not in seed_sql
    assert "JSON" not in seed_sql
    assert not any(key.startswith("latest_filter_map") for key in seed_params)
    assert "JSONExtractRaw(attributes_extra" in match_sql
    assert "JSONExtractArrayRaw(attributes_extra" in match_sql
    assert "attrs_string" in match_sql
    assert match_sql.count(" AND ") >= 5
    assert params["candidate_span_ids"] == ("span-a",)


def test_v2_span_seed_never_parses_unindexed_json_overflow() -> None:
    filters = [
        _time_filter(),
        _attribute_filter(
            "customer.tags",
            filter_type="array",
            filter_op="contains",
            filter_value=["vip"],
        ),
    ]
    builder = SpanListQueryBuilderV2(project_id=PROJECT_ID, filters=filters)

    sql, params = builder.build_filter_seed_page(
        slice_start=START,
        slice_end=END,
        limit=50,
    )

    assert "attributes_extra" not in sql
    assert "JSONType" not in sql
    assert "JSONExtract" not in sql
    assert "latest_filter_key_0" not in params


