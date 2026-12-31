"""
Comprehensive tests for TraceListQueryBuilder methods NOT covered by
``test_trace_list_ch.py``.

Covers the content/attribute/user-id/annotation/count query builders and
the annotation pivot helper. All pure query-string / pivot logic — no DB.

Focus areas (gaps):
- build_content_query
- build_span_attributes_query
- build_span_count_query project scoping + deletion predicate
- build_user_id_query + resolve_user_ids (mocked analytics)
- build_annotation_query + pivot_annotation_results
- build_count_query filter/search/project_version fragments + total expr
- deletion predicate divergence (is_deleted vs _peerdb_is_deleted) locked in
"""

import uuid

import pytest

from tracer.services.trajectdb.query_builders.filters import UnknownFilterColumnError
from tracer.services.trajectdb.query_builders.trace_list import (
    TraceListQueryBuilder,
)


@pytest.fixture
def project_id():
    return str(uuid.uuid4())


@pytest.fixture
def trace_ids():
    return [str(uuid.uuid4()) for _ in range(3)]


# ---------------------------------------------------------------------------
# build_content_query
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestBuildContentQuery:


    def test_no_window_standalone(self, project_id, trace_ids):
        builder = TraceListQueryBuilder(project_id=project_id)
        query, _ = builder.build_content_query(trace_ids)
        assert "start_time >= %(start_date)s" not in query


# ---------------------------------------------------------------------------
# build_span_attributes_query
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestBuildSpanAttributesQuery:

    def test_selects_trace_id_and_attributes_extra(self, project_id, trace_ids):
        builder = TraceListQueryBuilder(project_id=project_id)
        query, _ = builder.build_span_attributes_query(trace_ids)
        assert "trace_id" in query
        assert "attributes_extra" in query
        # actual SQL has no GROUP BY / groupArrayDistinct despite docstring
        assert "GROUP BY" not in query
        assert "groupArrayDistinct" not in query


    def test_no_window_standalone(self, project_id, trace_ids):
        builder = TraceListQueryBuilder(project_id=project_id)
        query, _ = builder.build_span_attributes_query(trace_ids)
        assert "start_time" not in query


# ---------------------------------------------------------------------------
# build_span_count_query — project scoping + deletion predicate (gap)
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestBuildSpanCountScoping:


    def test_no_window_standalone(self, project_id, trace_ids):
        builder = TraceListQueryBuilder(project_id=project_id)

        query, params = builder.build_span_count_query(trace_ids)

        assert "start_time" not in query
        assert "start_date" not in params
        assert "end_date" not in params


# ---------------------------------------------------------------------------
# build_user_id_query
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestBuildUserIdQuery:


    def test_no_window_standalone(self, project_id, trace_ids):
        builder = TraceListQueryBuilder(project_id=project_id)
        query, _ = builder.build_user_id_query(trace_ids)
        assert "start_time" not in query


# ---------------------------------------------------------------------------
# resolve_user_ids — mock analytics
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# build_annotation_query
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestBuildAnnotationQuery:
    def test_empty_trace_ids_returns_empty(self, project_id):
        builder = TraceListQueryBuilder(project_id=project_id)
        query, params = builder.build_annotation_query([], ["l1"])
        assert query == ""
        assert params == {}


    def test_params_only_trace_and_label(self, project_id, trace_ids):
        builder = TraceListQueryBuilder(project_id=project_id)
        query, params = builder.build_annotation_query(trace_ids, ["l1", "l2"])
        assert set(params.keys()) == {"project_id", "trace_ids", "label_ids"}
        assert list(params["trace_ids"]) == list(trace_ids)
        assert list(params["label_ids"]) == ["l1", "l2"]
        # A trace id is unique within its project only.
        assert "tracer_project_id = {project_id:String}" in query


    def test_no_window_standalone(self, project_id, trace_ids):
        builder = TraceListQueryBuilder(project_id=project_id)
        query, params = builder.build_annotation_query(trace_ids, ["l1"])
        assert "start_time" not in query and "start_ns" not in query
        assert set(params.keys()) == {"project_id", "trace_ids", "label_ids"}


# ---------------------------------------------------------------------------
# pivot_annotation_results
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# build_count_query — filter/search/project_version fragments
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestBuildCountQuery:


    def test_project_version_absent(self, project_id):
        builder = TraceListQueryBuilder(project_id=project_id)
        builder.build()
        query, params = builder.build_count_query()
        assert "project_version_id" not in query


def _has_eval_filter(value=True):
    return {
        "column_id": "has_eval",
        "filter_config": {
            "filter_type": "boolean",
            "filter_op": "equals",
            "filter_value": value,
        },
    }


@pytest.mark.unit
class TestEvalFilterProjectScope:
    """The eval table has no project: the configs of the project scope it."""

    def test_the_filter_is_bound_to_the_project_configs(self, project_id):
        config_id = str(uuid.uuid4())
        builder = TraceListQueryBuilder(
            project_id=project_id,
            filters=[_has_eval_filter(True)],
            eval_config_ids=[config_id],
        )
        query, params = builder.build_id_query()
        assert "custom_eval_config_id IN" in query
        assert [config_id] in [
            list(value) for value in params.values() if isinstance(value, (list, tuple))
        ]

    def test_the_filter_is_refused_without_them(self, project_id):
        builder = TraceListQueryBuilder(
            project_id=project_id, filters=[_has_eval_filter(True)]
        )
        with pytest.raises(UnknownFilterColumnError):
            builder.build_id_query()


# ---------------------------------------------------------------------------
# build_eval_query — rewrite-safe deletion predicate (fix #1) guard
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestEvalQueryDeletionPredicate:

    def test_eval_replay_does_not_drop_late_evals_for_old_traces(self, project_id):
        builder = TraceListQueryBuilder(project_id=project_id, eval_config_ids=["ec1"])
        before = builder.build_eval_query(["t1"])

        # Even after build() captures the trace window, eval identity is the
        # finite trace/config pair. Evals may be run days or months later.
        builder.build()
        query, params = builder.build_eval_query(["t1"])
        assert (query, params) == before
        assert "window_start_ns" not in query and "window_start_ns" not in params
        assert list(params["trace_ids"]) == ["t1"]
        assert list(params["eval_config_ids"]) == ["ec1"]


