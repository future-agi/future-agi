"""Structured span-attribute filters: what is accepted, and what they keep."""

from __future__ import annotations

from datetime import datetime

import pytest
from rest_framework import serializers

from tracer.serializers.filters import FilterListField
from tracer.services.trajectdb.query_builders.trace_view_helpers import (
    SpanViewListBuilder,
)
from tracer.services.trajectdb.query_service import TrajectDbQueryService
from tracer.tests._tdb_seed import seed_spans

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


# Each item narrows the list alone, and all of them hold for one span together.
_ITEMS = {
    "tags": ("customer.tags", "array", "contains", ["vip"]),
    "context": ("customer.context", "map", "contains", {"tier": "vip", "attempt": 2}),
    "status": ("final_status", "text", "equals", "Rejected"),
    "score": ("score", "number", "greater_than", 0.75),
    "reviewed": ("reviewed", "boolean", "equals", True),
}
_MATCH = {
    "customer.tags": ["vip", "beta"],
    "customer.context": {"tier": "vip", "attempt": 2, "region": "eu"},
    "final_status": "Rejected",
    "score": 0.9,
    "reviewed": True,
}
# For each item a span that meets all the others.
_NEAR = {
    "tags": {"customer.tags": ["vip-2"]},
    "context": {"customer.context": {"tier": "vip", "attempt": 3}},
    "status": {"final_status": "Accepted"},
    "score": {"score": 0.75},
    "reviewed": {"reviewed": False},
}


@pytest.mark.django_db
def test_the_span_list_mixes_array_map_and_scalar_filters(observe_project) -> None:
    project = str(observe_project.id)
    spans = {"match": _MATCH, **{name: {**_MATCH, **_NEAR[name]} for name in _NEAR}}
    seed_spans(
        {
            "project_id": project,
            "trace_id": f"{project}-trace",
            "id": name,
            "name": "step",
            "observation_type": "chain",
            "status": "OK",
            "start_time": START,
            "end_time": START,
            "span_attributes": attributes,
        }
        for name, attributes in spans.items()
    )

    def listed(*names):
        items = [
            _attribute_filter(key, filter_type=kind, filter_op=op, filter_value=value)
            for key, kind, op, value in (_ITEMS[name] for name in names)
        ]
        builder = SpanViewListBuilder(project_id=project, filters=[_time_filter(), *items])
        rows = TrajectDbQueryService().execute(*builder.build()).as_dicts()
        return {row["span_id"] for row in rows}

    for name in _ITEMS:
        assert listed(name) == set(spans) - {name}
    assert listed(*_ITEMS) == {"match"}


