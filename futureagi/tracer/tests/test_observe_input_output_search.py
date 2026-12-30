"""The Observe toolbar search: one reserved ``input_output`` contains leaf.

The leaf matches a span whose input OR output contains the text, literally
(``%`` and ``_`` are not wildcards) and case-insensitively, over the same
JSON-string-unwrapped value the input/output filters compare. It is bounded
to 1,024 UTF-8 bytes before any compiler sees it.
"""

from datetime import datetime, timedelta

import pytest
from django.db.models import Q
from rest_framework.exceptions import ValidationError

from tracer.serializers.filters import FilterItemField
from tracer.utils.filters import FilterEngine
from tracer.utils.input_output_search import validate_input_output_search

PROJECT = "11111111-1111-1111-1111-111111111111"
START = datetime(2026, 8, 8, 12)
UNWRAPPED_INPUT = (
    "if(startsWith(input, '\"') AND endsWith(input, '\"') "
    "AND JSONType(input) = 'String', JSONExtractString(input), input)"
)
UNWRAPPED_OUTPUT = UNWRAPPED_INPUT.replace("input", "output")


def search_filter(value="needle", **config):
    return {
        "column_id": "input_output",
        "display_name": "Input or output",
        "filter_config": {
            "col_type": "SYSTEM_METRIC",
            "filter_type": "text",
            "filter_op": "contains",
            "filter_value": value,
            **config,
        },
    }


def window():
    return {
        "column_id": "created_at",
        "filter_config": {
            "filter_type": "datetime",
            "filter_op": "between",
            "filter_value": [
                START.isoformat(),
                (START + timedelta(hours=1)).isoformat(),
            ],
        },
    }


# ── the request contract ────────────────────────────────────────────────────


@pytest.mark.unit
@pytest.mark.parametrize("value", ["", " \t\n", None, 42, [], "a" * 1025, "é" * 513])
def test_search_rejects_blank_non_string_and_oversized_values(value):
    with pytest.raises(ValidationError):
        FilterItemField().run_validation(search_filter(value))


@pytest.mark.unit
@pytest.mark.parametrize(
    "config",
    [
        {"filter_type": "number"},
        {"filter_op": "equals"},
        {"filter_op": "not_contains"},
        {"filter_op": "is_null"},
    ],
)
def test_search_only_accepts_text_contains(config):
    with pytest.raises(ValidationError):
        FilterItemField().run_validation(search_filter(**config))


@pytest.mark.unit
@pytest.mark.parametrize("value", ["é" * 512, "a" * 1024, " A_%'\\文 "])
def test_search_keeps_the_literal_needle_up_to_the_utf8_cap(value):
    item = search_filter(value)
    validated = FilterItemField().run_validation(item)
    assert validated["filter_config"]["filter_value"] == value


@pytest.mark.unit
def test_a_span_attribute_named_input_output_is_not_the_search():
    item = search_filter("", col_type="SPAN_ATTRIBUTE", filter_op="is_null")
    FilterItemField().run_validation(item)


@pytest.mark.unit
def test_validator_is_the_shared_bound():
    assert validate_input_output_search("text", "contains", "x" * 1024) == "x" * 1024
    with pytest.raises(ValueError):
        validate_input_output_search("text", "contains", "x" * 1025)


# ── the direct compilers ────────────────────────────────────────────────────


# ── the latest-state plans the bounded list path uses ───────────────────────


# ── the bounded list path: no wide-text scan before LIMIT ───────────────────


# ── the Postgres filter engine (eval tasks and other ORM readers) ───────────


@pytest.mark.unit
def test_postgres_engine_applies_the_search_as_input_or_output_icontains():
    q = FilterEngine.get_filter_conditions_for_system_metrics(
        [search_filter("50%_off")]
    )
    assert q == Q(input__icontains="50%_off") | Q(output__icontains="50%_off")


@pytest.mark.unit
@pytest.mark.parametrize(
    "item,field_map",
    [
        (search_filter(filter_op="equals"), None),
        (search_filter("x" * 1025), None),
        (search_filter(), {"trace_name": "trace_name"}),
    ],
)
def test_postgres_engine_never_widens_on_a_leaf_it_cannot_apply(item, field_map):
    q = FilterEngine.get_filter_conditions_for_system_metrics(
        [item], field_map=field_map
    )
    assert q == Q(pk__isnull=True)
