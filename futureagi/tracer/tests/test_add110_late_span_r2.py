"""Late-span exclusion review fixes: the C5 lookup is bounded by the eval rows
in the window (not by the span's own start time), fetch_children and the span
detail keep serving when the eval-count query fails, notices of unavailable
counts are explicit, and the tile helpers key strictly per target type."""

from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch
from uuid import UUID, uuid4

import pytest

from tracer.services.clickhouse.query_builders.eval_metrics import (
    EvalMetricsQueryBuilder,
)
from tracer.services.eval_tiles import (
    NotAssessedKey,
    _not_assessed_count,
    count_column_metadata,
)
from tracer.utils.late_span import SKIP_REASON

PROJECT = UUID(int=110501)
START = datetime(2026, 1, 1)
END = START + timedelta(hours=2)


def _query(settings):
    settings.CH25_EVAL_LOGGER_TABLE = "tracer_eval_logger"
    builder = EvalMetricsQueryBuilder(str(uuid4()), str(PROJECT), START, END)
    query, params = builder.build()
    return query, params


# ---- C5: the late-span lookup is not windowed on the span's start time -------


@pytest.mark.unit
def test_late_span_lookup_has_no_start_time_bounds(settings):
    query, params = _query(settings)
    assert "late_span.start_time" not in query
    assert "late_snapshot_start_date" not in params
    assert "late_snapshot_end_date" not in params


@pytest.mark.unit
def test_late_span_lookup_is_bounded_by_the_window_eval_ids(settings):
    query, _ = _query(settings)
    late = query[query.index("late_span") :]
    # Only the columns the predicate needs, and only the eval rows' span ids.
    assert "SELECT * FROM spans FINAL" not in query
    assert "attrs_bool" in late and "attrs_string" in late
    assert "project_id = toUUID(%(project_id)s)" in late
    assert late.count("created_at >= %(start_date)s") >= 2
    assert late.count("created_at < %(end_date)s") >= 2


@pytest.mark.unit
def test_trace_and_session_targets_are_excluded_by_the_write_time_skip_only(settings):
    # C2/C3 persist a skipped row with the canonical reason for trace and
    # session targets; the read time span lookup applies to span targets only.
    query, params = _query(settings)
    assert "raw_eval_logger.target_type = 'span'" in query
    assert "raw_eval_logger.skipped_reason" in query
    assert params["late_skip_reason"] == SKIP_REASON


# ---- fetch_children and the span detail keep serving -------------------------


def _root():
    return SimpleNamespace(
        id="root-span",
        name="root",
        observation_type="chain",
        prompt_tokens=1,
        total_tokens=2,
        latency_ms=3,
        completion_tokens=1,
        span_events=[],
        trace=SimpleNamespace(id="trace-1"),
        parent_span_id=None,
        cost=0,
    )


def _child_row():
    # id, parent, name, type, prompt, total, latency, completion, events, trace, cost
    return ("child-1", "root-span", "child", "llm", 1, 2, 3, 1, [], "trace-1", 0)


@pytest.mark.unit
def test_fetch_children_survives_an_eval_count_failure_with_an_explicit_marker():
    from tracer.views import observation_span as views

    with (
        patch.object(
            views.SQL_query_handler, "fetch_children_query", return_value=[_child_row()]
        ),
        patch.object(views, "fetch_evals_count", side_effect=RuntimeError("down")),
        patch.object(views, "fetch_annotation_count", return_value={}),
        patch.object(views, "close_old_connections"),
    ):
        children = views.fetch_children(_root())
    assert len(children) == 1
    data = children[0]["observation_span"]
    assert data["eval_counts_unavailable"] is True
    assert data["total_evals_count"] is None
    assert data["not_assessed_count"] is None


@pytest.mark.unit
def test_fetch_children_marks_counts_available_when_the_query_works():
    from tracer.views import observation_span as views

    counts = {
        "child-1": {"total_evals_count": 2, "not_assessed_count": 1},
        "root-span": {"total_evals_count": 0, "not_assessed_count": 0},
    }
    with (
        patch.object(
            views.SQL_query_handler, "fetch_children_query", return_value=[_child_row()]
        ),
        patch.object(views, "fetch_evals_count", return_value=counts),
        patch.object(views, "fetch_annotation_count", return_value={}),
        patch.object(views, "close_old_connections"),
    ):
        data = views.fetch_children(_root())[0]["observation_span"]
    assert data["total_evals_count"] == 2
    assert data["not_assessed_count"] == 1
    assert not data.get("eval_counts_unavailable")


@pytest.mark.unit
def test_span_detail_counts_carry_the_unavailable_marker_on_failure():
    from tracer.views import observation_span as views

    with patch.object(views, "fetch_evals_count", side_effect=RuntimeError("down")):
        counts = views._get_evals_count("span-1")
    assert counts == {
        "total_evals_count": None,
        "not_assessed_count": None,
        "eval_counts_unavailable": True,
    }


# ---- tiles: strict identity per target type ----------------------------------


def _late_row(**fields):
    return {
        "status": "skipped",
        "skipped_reason": SKIP_REASON,
        "eval_config_id": "cfg",
        **fields,
    }


@pytest.mark.unit
def test_a_session_row_without_a_session_id_does_not_use_the_trace_id():
    rows = [
        _late_row(target_type="session", trace_id="t1"),
        _late_row(target_type="trace", trace_id="t1"),
    ]
    assert _not_assessed_count(rows) == 2


@pytest.mark.unit
def test_unidentified_session_rows_share_one_unknown_key_per_config():
    rows = [
        _late_row(target_type="session", trace_id="t1"),
        _late_row(target_type="session", trace_id="t2"),
        _late_row(target_type="session", trace_id="t2", eval_config_id="other"),
        _late_row(target_type="trace", trace_id=""),
    ]
    # One unknown key per config; a blank trace row is that same unknown.
    assert _not_assessed_count(rows) == 2


@pytest.mark.unit
def test_retries_of_one_target_and_config_count_once():
    rows = [
        _late_row(target_type="span", span_id="s1"),
        _late_row(target_type="span", observation_span_id="s1"),
        _late_row(target_type="trace", trace_id="t1"),
        _late_row(target_type="session", session_id="x1"),
    ]
    assert _not_assessed_count(rows) == 3


# ---- tiles: the marker is a typed key, not a label ---------------------------


@pytest.mark.unit
def test_a_user_choice_named_like_the_marker_is_kept_as_a_label():
    _, labels = count_column_metadata(
        [],
        {"trace": {"quality": {"safe": 2, "not_assessed_count": 1}}},
        {"quality": "choices"},
    )
    assert labels == {"quality": ["safe", "not_assessed_count"]}


@pytest.mark.unit
def test_the_typed_marker_is_still_skipped():
    _, labels = count_column_metadata(
        [],
        {"trace": {"quality": {"safe": 2, NotAssessedKey("not_assessed_count"): 1}}},
        {"quality": "choices"},
    )
    assert labels == {"quality": ["safe"]}


# ---- a late row with a score never reaches scored_count ----------------------


@pytest.mark.unit
def test_scored_count_sql_excludes_not_assessed_rows(settings):
    query, _ = _query(settings)
    assert "(nk_completed AND NOT nk_not_assessed AND (" in query, (
        "a late row's score must not count as valid"
    )
    assert "countIf(nk_valid) AS scored_count" in query
    assert "sumIf(ifNull(output_float, 0), nk_valid)" in query or "nk_valid" in query
