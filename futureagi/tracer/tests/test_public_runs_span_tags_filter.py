"""Unit tests for span-level tags filtering on the public runs API."""

from __future__ import annotations

import pytest

from tracer.services.trajectdb.query_builders.filters import TrajectDbFilterCompiler
from tracer.services.public_query.fields import RUNS, SPAN_OWN_TAGS_COLUMN, TRACES
from tracer.services.public_query.translator import compile_public_filter

pytestmark = pytest.mark.unit

PROJECT_ID = "00000000-0000-4000-8000-000000000001"


def test_public_runs_tags_compiles_to_span_tags_while_traces_keeps_native_tags():
    run_filters = compile_public_filter(RUNS, 'contains(tags, "vip")')
    trace_filters = compile_public_filter(TRACES, 'contains(tags, "vip")')

    assert run_filters[0]["column_id"] == SPAN_OWN_TAGS_COLUMN
    assert trace_filters[0]["column_id"] == "tags"


@pytest.mark.parametrize("bad_op", ["not_contains", "equals", "in", "is_null"])
def test_span_tags_rejects_non_contains_operators(bad_op):
    fb = TrajectDbFilterCompiler(query_mode="span", project_id=PROJECT_ID)
    leaf = {
        "column_id": SPAN_OWN_TAGS_COLUMN,
        "filter_config": {
            "col_type": "SYSTEM_METRIC",
            "filter_type": "array",
            "filter_op": bad_op,
            "filter_value": ["vip"],
        },
    }
    with pytest.raises(ValueError, match="span tags supports only"):
        fb.translate([leaf])
