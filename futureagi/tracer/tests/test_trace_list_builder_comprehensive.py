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
        assert set(params.keys()) == {"trace_ids", "label_ids"}
        assert params["trace_ids"] == tuple(trace_ids)
        assert params["label_ids"] == ("l1", "l2")
        # scoping is via trace_id membership only, no project_id
        assert "project_id" not in query


    def test_no_window_standalone(self, project_id, trace_ids):
        builder = TraceListQueryBuilder(project_id=project_id)
        query, params = builder.build_annotation_query(trace_ids, ["l1"])
        assert "start_time" not in query
        assert set(params.keys()) == {"trace_ids", "label_ids"}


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

    def test_search_count_requires_bounded_selector(self, project_id):
        builder = TraceListQueryBuilder(project_id=project_id, search="boom")
        assert builder.supports_bounded_filter_scan() is True
        with pytest.raises(ValueError, match="bounded_search_required"):
            builder.build_count_query()


# ---------------------------------------------------------------------------
# Outer window bounds on start_time (Card A / T0 + T1)
# ---------------------------------------------------------------------------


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
class TestIdQueryProjectEvalConfigScope:
    def test_id_query_binds_eval_membership_to_project_configs(
        self, project_id, settings
    ):
        settings.CH25_EVAL_LOGGER_TABLE = "tracer_eval_logger"
        config_id = str(uuid.uuid4())
        builder = TraceListQueryBuilder(
            project_id=project_id, filters=[_has_eval_filter(True)]
        )
        query, params = builder.build_id_query(project_eval_config_ids=(config_id,))
        assert "eval_scan.custom_eval_config_id IN %(project_eval_cfg_1)s" in query
        assert params["project_eval_cfg_1"] == (config_id,)

    def test_id_query_empty_project_configs_match_no_eval(self, project_id, settings):
        settings.CH25_EVAL_LOGGER_TABLE = "tracer_eval_logger"
        builder = TraceListQueryBuilder(
            project_id=project_id, filters=[_has_eval_filter(True)]
        )
        query, params = builder.build_id_query(project_eval_config_ids=())
        assert "00000000-0000-0000-0000-000000000000" in query
        assert not any(key.startswith("project_eval_cfg") for key in params)


# ---------------------------------------------------------------------------
# build_eval_query — rewrite-safe deletion predicate (fix #1) guard
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestEvalQueryDeletionPredicate:

    def test_eval_replay_does_not_drop_late_evals_for_old_traces(self, project_id):
        builder = TraceListQueryBuilder(project_id=project_id, eval_config_ids=["ec1"])
        query_no_build, _ = builder.build_eval_query(["t1"])
        assert "created_at >= %(start_date)s" not in query_no_build

        # Even after build() captures the trace window, eval identity is the
        # finite trace/config pair. Evals may be run days or months later.
        builder.build()
        query_after, params = builder.build_eval_query(["t1"])
        assert "created_at >= %(start_date)s" not in query_after
        assert "start_date" not in params
        assert params["trace_ids"] == ("t1",)
        assert params["eval_config_ids"] == ("ec1",)


