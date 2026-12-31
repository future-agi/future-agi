"""Comprehensive unit tests for the v1 ``SpanListQueryBuilder``.

Covers GAPS not already exercised by ``test_ch25_span_list_builder.py`` (which
pins the *v2* subclass) or ``test_span_list_custom_columns.py`` (content-query
typed maps + flatten helper):

  * the v1 builder's ``build`` / ``build_count_query`` / ``build_id_query``
    SQL shape (project scope, time window, pagination, ordering),
  * ``build_eval_query`` semantics under the DEFAULT (legacy) eval-logger
    table — grouping, per-status averaging, and (being rewrite-EXCLUDED) both
    delete guards ``_peerdb_is_deleted = 0 AND (deleted = 0 OR deleted IS NULL)``,
  * ``build_annotation_query`` (model_hub_score, still peerdb-gated),
  * empty-input ``("", {})`` contracts for all three helpers,
  * both static pivots: ``pivot_eval_results`` (SCORE ×100, PASS_FAIL
    pass_rate, CHOICES per-choice %, error / non-terminal markers, empty)
    and ``pivot_annotation_results`` (numeric / star / thumbs / categorical /
    text / raw).

These are pure query-string / pivot-logic tests — NO ClickHouse, NO DB.
"""

from __future__ import annotations


import pytest

from tracer.services.trajectdb.query_builders.span_list import SpanListQueryBuilder

pytestmark = pytest.mark.unit


PROJECT_ID = "11111111-1111-1111-1111-111111111111"
EVAL_CONFIG_ID = "22222222-2222-2222-2222-222222222222"
LABEL_ID = "33333333-3333-3333-3333-333333333333"


def _make_builder(
    filters=None,
    sort_params=None,
    eval_config_ids=None,
    annotation_label_ids=None,
    project_id=PROJECT_ID,
    project_ids=None,
    page_number=0,
    page_size=50,
    end_user_id=None,
    project_version_id=None,
):
    return SpanListQueryBuilder(
        project_id=project_id,
        project_ids=project_ids,
        page_number=page_number,
        page_size=page_size,
        filters=filters or [],
        sort_params=sort_params or [],
        eval_config_ids=eval_config_ids or [],
        annotation_label_ids=annotation_label_ids or [],
        end_user_id=end_user_id,
        project_version_id=project_version_id,
    )


# --------------------------------------------------------------------------- #
# build() — main paginated span list
# --------------------------------------------------------------------------- #
class TestBuild:


    def test_no_project_version_fragment_when_absent(self):
        sql, _ = _make_builder().build()
        assert "project_version_id = %(project_version_id)s" not in sql


    def test_no_end_user_id_uses_bare_scan(self):
        sql, _ = _make_builder().build()
        assert "resolved_end_user_id" not in sql
        assert "end_user_id_remap" not in sql


# --------------------------------------------------------------------------- #
# build_count_query()
# --------------------------------------------------------------------------- #
class TestBuildCountQuery:


    def test_no_pagination_or_order(self):
        sql, _ = _make_builder().build_count_query()
        assert "LIMIT %(limit)s" not in sql
        assert "ORDER BY" not in sql


# --------------------------------------------------------------------------- #
# build_id_query()
# --------------------------------------------------------------------------- #


# --------------------------------------------------------------------------- #
# build_content_query() — empty contract only (typed maps covered elsewhere)
# --------------------------------------------------------------------------- #


# --------------------------------------------------------------------------- #
# build_eval_query() — Phase 2
# --------------------------------------------------------------------------- #
class TestBuildEvalQuery:
    def test_empty_span_ids_returns_empty(self):
        sql, params = _make_builder(eval_config_ids=[EVAL_CONFIG_ID]).build_eval_query(
            span_ids=[]
        )
        assert sql == "" and params == {}

    def test_empty_eval_config_ids_returns_empty(self):
        sql, params = _make_builder(eval_config_ids=[]).build_eval_query(
            span_ids=["s1"]
        )
        assert sql == "" and params == {}

    def test_params_are_fresh_dict(self):
        # A fresh dict is built — only span_ids + eval_config_ids, no project_id.
        _, params = _make_builder(eval_config_ids=[EVAL_CONFIG_ID]).build_eval_query(
            span_ids=["s1", "s2"]
        )
        assert set(params.keys()) == {"span_ids", "eval_config_ids"}
        assert list(params["span_ids"]) == ["s1", "s2"]
        assert list(params["eval_config_ids"]) == [EVAL_CONFIG_ID]


# --------------------------------------------------------------------------- #
# build_annotation_query() — Phase 3
# --------------------------------------------------------------------------- #
class TestBuildAnnotationQuery:
    def test_empty_span_ids_returns_empty(self):
        sql, params = _make_builder(
            annotation_label_ids=[LABEL_ID]
        ).build_annotation_query(span_ids=[])
        assert sql == "" and params == {}

    def test_empty_label_ids_returns_empty(self):
        sql, params = _make_builder(annotation_label_ids=[]).build_annotation_query(
            span_ids=["s1"]
        )
        assert sql == "" and params == {}


# --------------------------------------------------------------------------- #
# pivot_eval_results() — static pivot
# --------------------------------------------------------------------------- #


# --------------------------------------------------------------------------- #
# pivot_annotation_results() — static pivot
# --------------------------------------------------------------------------- #
