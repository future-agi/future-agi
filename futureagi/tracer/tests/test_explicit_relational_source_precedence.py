"""Offline dispatch regressions: explicit relational sources are not native aliases."""


import pytest

from tracer.serializers.filters import EvalTaskFiltersField
from tracer.services.trajectdb.query_builders.base import BaseQueryBuilder
from tracer.tests.test_session_entity_filter_membership import (
    _filter,
)

pytestmark = pytest.mark.unit
PROJECT = "00000000-0000-4000-8000-000000000001"
METHODS = (
    "_build_system_metric_condition",
    "_build_eval_condition",
    "_build_annotation_condition",
    "_build_span_attr_condition",
    "_build_annotator_condition",
    "_build_my_annotations_condition",
    "_build_has_eval_condition",
    "_build_has_annotation_condition",
)


@pytest.mark.parametrize("source", ["SPAN_ATTRIBUTE", "EVAL_METRIC", "ANNOTATION"])
@pytest.mark.parametrize("key", ["created_at", "start_time"])
def test_saved_task_relational_date_name_does_not_become_native_window(source, key):
    native = _filter(
        "created_at",
        ["2026-09-01", "2026-09-07"],
        kind="datetime",
        operation="between",
        source="SYSTEM_METRIC",
    )
    item = _filter(key, 1, kind="number", operation="greater_than", source=source)
    validated = EvalTaskFiltersField().run_validation({"filters": [native, item]})
    assert validated["filters"][1]["filter_config"]["col_type"] == source
    assert not BaseQueryBuilder.is_datetime_filter(validated["filters"][1])
    assert BaseQueryBuilder.parse_time_range(validated["filters"], strict=True) == (
        BaseQueryBuilder.parse_time_range([native], strict=True)
    )


@pytest.mark.parametrize("source", [None, "NORMAL", "SYSTEM_METRIC", "METADATA"])
@pytest.mark.parametrize("key", ["created_at", "start_time"])
def test_base_legacy_native_and_metadata_dates_retain_strict_handling(source, key):
    native = _filter(
        key,
        ["2026-09-01", "2026-09-07"],
        kind="datetime",
        operation="between",
        source=source,
    )
    control = _filter(
        "created_at",
        ["2026-09-01", "2026-09-07"],
        kind="datetime",
        operation="between",
        source="SYSTEM_METRIC",
    )
    assert BaseQueryBuilder.is_datetime_filter(native)
    assert BaseQueryBuilder.parse_time_range([native], strict=True) == (
        BaseQueryBuilder.parse_time_range([control], strict=True)
    )
    malformed = _filter(key, 1, kind="number", operation="greater_than", source=source)
    with pytest.raises(ValueError, match="must use the datetime filter type"):
        BaseQueryBuilder.parse_time_range([malformed], strict=True)
