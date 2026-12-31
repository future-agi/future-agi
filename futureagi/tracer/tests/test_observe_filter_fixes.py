"""Regression tests for Observe trace output, environment/release, and thumbs filters."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from tracer.services.trajectdb.writers.adapter import (
    extract_environment,
    extract_release,
)
from tracer.tests._tdb_lists import listed_spans
from tracer.tests._tdb_seed import seed_spans

AT = datetime(2026, 12, 1, 9, tzinfo=UTC)


def _trace_filter(
    col_id: str, op: str, value, *, col_type: str = "SYSTEM_METRIC", ftype: str = "text"
):
    return [
        {
            "column_id": col_id,
            "filter_config": {
                "col_type": col_type,
                "filter_type": ftype,
                "filter_op": op,
                "filter_value": value,
            },
        }
    ]


def _seed(**spans):
    """A project with one trace of one span for each name, with these fields."""
    project = str(uuid4())
    seed_spans(
        [
            {
                "id": name,
                "project_id": project,
                "trace_id": str(uuid4()),
                "name": "turn",
                "observation_type": "llm",
                "start_time": AT,
                "end_time": AT,
                **fields,
            }
            for name, fields in spans.items()
        ]
    )
    return project


def _listed(project, filters):
    return listed_spans(project, filters, start=AT, end=AT + timedelta(hours=1))


@pytest.mark.integration
def test_output_equals_filter_targets_normalized_output_column():
    project = _seed(
        match={"output": "lighthouse-birch"},
        longer={"output": "lighthouse-birch-2"},
        # The text as another field of the span.
        elsewhere={"output": "other", "input": "lighthouse-birch"},
        attribute={"output": "other", "span_attributes": {"note": "lighthouse-birch"}},
    )

    assert _listed(project, _trace_filter("output", "equals", "lighthouse-birch")) == {
        "match"
    }


@pytest.mark.integration
def test_output_is_null_and_is_not_null_filter_handles_empty_json_string():
    project = _seed(
        missing={"output": None}, empty={"output": ""}, said={"output": "hello"}
    )

    assert _listed(project, _trace_filter("output", "is_null", None)) == {
        "missing",
        "empty",
    }
    assert _listed(project, _trace_filter("output", "is_not_null", None)) == {"said"}


@pytest.mark.integration
@pytest.mark.parametrize(
    "needle",
    ['say "hi"', "line1\nline2", r"a\b", "a<b>c", "a&b", "café", "a/b", "/v1/chat"],
)
def test_input_contains_finds_text_that_json_escapes(needle):
    project = _seed(
        match={"input": f"before {needle} after"}, other={"input": "before after"}
    )

    assert _listed(project, _trace_filter("input", "contains", needle)) == {"match"}


@pytest.mark.integration
@pytest.mark.parametrize(
    ("op", "expected"),
    [("not_contains", {"other"}), ("not_equals", {"other", "longer"})],
)
def test_input_negative_filters_keep_only_the_spans_without_the_text(op, expected):
    project = _seed(
        match={"input": "lighthouse-birch"},
        longer={"input": "the lighthouse-birch tree"},
        other={"input": "something else"},
    )

    assert _listed(project, _trace_filter("input", op, "lighthouse-birch")) == expected


def test_environment_and_release_extract_otel_precedence():
    assert (
        extract_environment(
            {"deployment.environment": "prod"},
            {"deployment.environment": "staging"},
        )
        == "prod"
    )
    assert (
        extract_environment(
            {"langfuse.environment": "canary", "deployment.environment": "prod"},
            {},
        )
        == "canary"
    )
    assert (
        extract_environment(
            {},
            {"deployment.environment.name": "staging"},
        )
        == "staging"
    )
    assert extract_environment({}, {}) == "default"

    assert (
        extract_release(
            {"release": "r1", "service.version": "r2"},
            {},
        )
        == "r1"
    )
    assert (
        extract_release(
            {},
            {"service.version": "2.4.0"},
        )
        == "2.4.0"
    )
    assert (
        extract_release(
            {"langfuse.release": "lf-1", "release": "r1"},
            {},
        )
        == "lf-1"
    )
    assert extract_release({}, {}) == ""
