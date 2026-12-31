"""Evaluation count mode and filter scoping on native TrajectDB builders."""
import ast
from pathlib import Path

import pytest

from tracer.services.trajectdb.query_builders.filters import (
    TrajectDbFilterCompiler,
    UnknownFilterColumnError,
)
from tracer.services.trajectdb.query_builders.span_list import SpanListQueryBuilder
from tracer.services.trajectdb.query_builders.trace_list import TraceListQueryBuilder
from tracer.services.trajectdb.query_builders.voice_call_list import (
    VoiceCallListQueryBuilder,
)

pytestmark = pytest.mark.unit
PROJECT = "00000000-0000-4000-8000-000000000001"
TRACE = "00000000-0000-4000-8000-000000000002"
CONFIG = "00000000-0000-4000-8000-000000000003"
def test_eval_count_mode_changes_only_the_eval_projection():
    for cls, ids in ((TraceListQueryBuilder, [TRACE]), (SpanListQueryBuilder, ["span-1"])):
        builder = cls(project_id=PROJECT, eval_config_ids=[CONFIG])
        plain, plain_params = builder.build_eval_query(ids)
        counted, counted_params = builder.build_eval_query(ids, count_mode=True)
        assert "eval_count" not in plain
        assert "eval_count" in counted
        assert plain_params["eval_config_ids"] == counted_params["eval_config_ids"]
def test_default_filter_path_keeps_values_bound_and_allows_every_attempt():
    compiler = TrajectDbFilterCompiler(alias="s")
    sql, params = compiler.translate([{"column_id":"status", "filter_config":{"filter_op":"equals", "filter_value":"Passed"}}])
    assert "Passed" not in sql
    assert params
    assert "s.status" in sql
@pytest.mark.parametrize("builder_cls", [TraceListQueryBuilder, SpanListQueryBuilder, VoiceCallListQueryBuilder])
def test_list_builders_keep_project_and_time_scope(builder_cls):
    builder = builder_cls(project_id=PROJECT, filters=[{"column_id":"start_time", "filter_config":{"filter_type":"datetime", "filter_op":"between", "filter_value":["2026-01-01T00:00:00Z", "2026-01-02T00:00:00Z"]}}])
    sql, params = builder.build()
    assert "project_id" in sql
    assert "start_ns" in sql
    assert params["project_id"] == PROJECT
def test_unknown_filter_column_is_rejected_in_strict_mode():
    with pytest.raises(UnknownFilterColumnError):
        TrajectDbFilterCompiler(alias="").translate([{"column_id":"status;DROP", "filter_config":{"filter_op":"equals", "filter_value":"x"}}], strict=True)
def test_observe_views_do_not_construct_unscoped_legacy_builders():
    views = Path(__file__).resolve().parents[1] / "views"
    for filename in ("trace.py", "observation_span.py"):
        tree = ast.parse((views / filename).read_text())
        assert not any(isinstance(n, ast.Import) and any(a.name.startswith("legacy_backend") for a in n.names) for n in ast.walk(tree))
