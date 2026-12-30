"""Observed Boolean picker generation from synthetic attributes, not customer data."""

from copy import deepcopy

import pytest
import replay_observe_filters as replay
from rest_framework.exceptions import ValidationError
from tracer.serializers.filters import FilterItemField


def attribute(values, family="SPAN_ATTRIBUTE"):
    return {
        "name": "key",
        "col_type": family,
        "resolved_type": "boolean",
        "seeds": [{"type": "boolean", "value": v} for v in values],
    }


def memberships(attr):
    return [
        (label, leaves, blocked)
        for label, leaves, blocked in replay.variants(attr)
        if label.startswith(("boolean:in:", "boolean:not_in:"))
    ]


@pytest.mark.parametrize(
    "values,expected,blocked_count",
    [
        ([], [], 4),
        ([False], [[False]], 2),
        ([True], [[True]], 2),
        ([False, True], [[False], [True], [False, True]], 0),
        ([True, False, True], [[True], [False], [True, False]], 0),
        ([0, 1, "false", None, False], [[False]], 2),
    ],
)
def test_only_observed_typed_values_and_explicit_missing_multiple(
    values, expected, blocked_count
):
    attr = attribute(values)
    original = deepcopy(attr)
    generated = memberships(attr)
    assert attr == original
    assert len([b for _, _, b in generated if b]) == blocked_count
    for op in ("in", "not_in"):
        ready = [
            leaves[0]
            for label, leaves, blocked in generated
            if label.startswith(f"boolean:{op}:") and not blocked
        ]
        assert [item["filter_config"]["filter_value"] for item in ready] == expected
        for item in ready:
            cfg = item["filter_config"]
            assert (
                cfg["filter_type"] == "text"
            )  # public picker envelope, not plain bool IN
            assert cfg["attribute_value_types"] == ["boolean"] * len(
                cfg["filter_value"]
            )
            assert all(type(v) is bool for v in cfg["filter_value"])
            assert FilterItemField().run_validation(deepcopy(item)) == item
    assert all(leaves == [] for _, leaves, blocked in generated if blocked)


@pytest.mark.parametrize(
    "family", ["SYSTEM_METRIC", "EVAL_METRIC", "ANNOTATION", "NORMAL"]
)
def test_picker_extension_does_not_broaden_other_families(family):
    assert memberships(attribute([False, True], family)) == []


def test_boolean_envelope_in_is_still_not_the_public_contract():
    item = replay.raw_leaf(attribute([False]), "boolean", "in", [False])
    with pytest.raises(ValidationError, match="Unsupported filter_op"):
        FilterItemField().run_validation(item)


def test_new_cases_leave_existing_equality_and_mixed_request_recipes_unchanged():
    attrs = [
        attribute([False, True]),
        {
            "name": "number",
            "resolved_type": "number",
            "seeds": [{"type": "number", "value": 2}],
        },
    ]
    plan = replay.make_plan(
        {
            "scope": {
                "organization_id": "org",
                "workspace_id": "ws",
                "project_id": "project",
            },
            "attributes": attrs,
        },
        replay.utc("2026-09-05T00:00:00Z"),
        ("traces",),
        1,
    )
    assert plan["version"] == 6
    assert (
        len(
            [
                c
                for c in plan["cases"]
                if c["variant"].startswith(("boolean:in:", "boolean:not_in:"))
            ]
        )
        == 18
    )
    for case_item in plan["cases"]:
        assert (
            case_item["id"]
            == replay.digest({k: v for k, v in case_item.items() if k != "id"})[:24]
        )
        if case_item["variant"].startswith("mixed:"):
            import json

            filters = json.loads(case_item["request"]["params"]["filters"])
            assert [f["filter_config"]["filter_op"] for f in filters[1:]] == [
                "equals",
                "equals",
            ]
