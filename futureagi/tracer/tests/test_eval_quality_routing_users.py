"""SQL-shape tests: users/voice eval readers route through the eval-quality projection.

No database, no ClickHouse.
"""

import uuid

import pytest

from tracer.services.clickhouse.query_builders.user_list import UserListQueryBuilder
from tracer.services.clickhouse.query_builders.voice_call_list import (
    VoiceCallListQueryBuilder,
)
from tracer.utils.late_span import SKIP_REASON

PROJECT = str(uuid.UUID(int=11))
OTHER_PROJECT = str(uuid.UUID(int=12))
CONFIG = str(uuid.UUID(int=1))
USER = str(uuid.UUID(int=31))


def _users(**kwargs):
    return UserListQueryBuilder(
        organization_id=str(uuid.uuid4()), project_ids=[PROJECT], **kwargs
    )


@pytest.fixture(params=["tracer_eval_logger", "tracer_eval_logger_v2"])
def eval_table(request, settings):
    settings.CH25_EVAL_LOGGER_TABLE = request.param
    return request.param


def test_users_eval_query_excludes_not_assessed(eval_table):
    sql, params = _users().build_eval_query(
        [USER], allowed_eval_config_ids_by_project={PROJECT: [CONFIG]}
    )
    assert "late_span" in sql and "FROM spans FINAL" in sql
    assert "%(late_skip_reason)s" in sql
    assert params["late_skip_reason"] == SKIP_REASON
    assert "countIf(eval_scan.output_bool = 1 AND NOT " in sql
    assert "avgIf(eval_scan.output_float, NOT " in sql
    assert "AS not_assessed_count" in sql
    # Bounded by the same eval rows, project, config and user window.
    assert "(toString(trace_id), id) IN (SELECT toString(eval_scan.trace_id)" in sql
    assert "INNER JOIN user_traces AS ut" in sql
    # Scoping preserved.
    assert params["eval_project_id_0"] == PROJECT
    assert params["eval_config_ids_0"] == (CONFIG,)
    assert params["eval_eu_ids"] == (USER,)
    assert "ut.project_id = toUUID(%(eval_project_id_0)s)" in sql
    assert "project_id = toUUID(%(eval_project_id_0)s)" in sql
    if eval_table.endswith("_v2"):
        assert "'completed' AS status" in sql
    else:
        assert "tracer_eval_logger AS eval_scan FINAL" in sql


def test_users_eval_query_multi_project_scopes_each_project(eval_table):
    sql, params = _users().build_eval_query(
        [USER],
        allowed_eval_config_ids_by_project={
            PROJECT: [CONFIG],
            OTHER_PROJECT: [CONFIG],
        },
    )
    assert params["eval_project_id_0"] == min(PROJECT, OTHER_PROJECT)
    assert params["eval_project_id_1"] == max(PROJECT, OTHER_PROJECT)
    assert "project_id = toUUID(%(eval_project_id_0)s)" in sql
    assert "project_id = toUUID(%(eval_project_id_1)s)" in sql
    assert sql.count("FROM spans FINAL") >= 2


def test_users_eval_query_flat_config_scope(eval_table):
    sql, params = _users().build_eval_query([USER], allowed_eval_config_ids=[CONFIG])
    assert params["allowed_eval_config_ids"] == (CONFIG,)
    assert params["eval_late_project_id_0"] == PROJECT
    assert "eval_scan.custom_eval_config_id IN %(allowed_eval_config_ids)s" in sql
    assert "FROM spans FINAL" in sql
    assert "AS not_assessed_count" in sql


def test_users_eval_query_empty_unchanged():
    assert _users().build_eval_query([], allowed_eval_config_ids=[CONFIG]) == ("", {})


@pytest.mark.parametrize("count_mode", [False, True])
def test_voice_eval_query_excludes_not_assessed(eval_table, count_mode):
    builder = VoiceCallListQueryBuilder(project_id=PROJECT, eval_config_ids=[CONFIG])
    sql, params = builder.build_eval_query(["t1"], count_mode=count_mode)
    assert "late_span" in sql and "FROM spans FINAL" in sql
    assert "%(late_skip_reason)s" in sql
    assert params["late_skip_reason"] == SKIP_REASON
    assert params["late_project_id_0"] == PROJECT
    assert "project_id = toUUID(%(late_project_id_0)s)" in sql
    # window bounded by the page's traces and configs
    assert "window_eval.trace_id IN %(trace_ids)s" in sql
    assert "window_eval.custom_eval_config_id IN %(eval_config_ids)s" in sql
    assert params["trace_ids"] == ("t1",)
    assert params["eval_config_ids"] == (CONFIG,)
    assert "AS not_assessed_count" in sql
    assert "AND NOT latest_not_assessed" in sql
    assert "countIf(NOT latest_not_assessed) AS eval_count" in sql
    assert "count() AS eval_count" not in sql
    if count_mode:
        assert "NOT latest_not_assessed) AS pass_count" in sql
        assert "NOT latest_not_assessed) AS fail_count" in sql


def test_voice_eval_query_pivot_positional_columns_unchanged(eval_table):
    sql, _ = VoiceCallListQueryBuilder(
        project_id=PROJECT, eval_config_ids=[CONFIG]
    ).build_eval_query(["t1"])
    order = [
        sql.index(name)
        for name in (
            "AS trace_id",
            "AS eval_config_id",
            "AS avg_score",
            "AS pass_rate",
            "AS success_count",
            "AS error_count",
            "AS eval_count",
            "AS str_lists",
            "AS skipped_count",
        )
    ]
    assert order == sorted(order)
    assert sql.index("AS skipped_reason") < sql.index("AS not_assessed_count")


def test_voice_eval_query_no_configs_unchanged():
    assert VoiceCallListQueryBuilder(project_id=PROJECT).build_eval_query(["t"]) == (
        "",
        {},
    )
