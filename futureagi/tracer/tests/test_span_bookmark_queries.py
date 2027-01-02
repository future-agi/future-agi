"""Bookmarked span list, live task and Ask queries without database reads."""

from typing import Any
from unittest.mock import MagicMock
from uuid import UUID

import pytest

from tracer.models.trace import TraceOverlay
from tracer.selectors.eval_tasks.row_resolver import _task_ui_filters
from tracer.selectors.trace_filter_reads import read_bounded_filter_page
from tracer.services import instant_eval_rows
from tracer.services.clickhouse.external_id_sets import externalize_id_sets
from tracer.services.clickhouse.query_builders.latest_filter_predicates import (
    UnsupportedFilterShapeError,
)
from tracer.services.clickhouse.v2.query_builders.span_list import (
    SpanListQueryBuilderV2,
)

PROJECT = str(UUID(int=1))
OTHER = str(UUID(int=2))
BOOKMARK: dict[str, Any] = {
    "column_id": "trace_bookmarked",
    "filter_config": {
        "filter_type": "boolean",
        "filter_op": "equals",
        "filter_value": True,
    },
}


def _bookmarks(
    monkeypatch: pytest.MonkeyPatch, pairs: list[tuple[str, str]]
) -> MagicMock:
    lookup = MagicMock()
    ordered = lookup.return_value.order_by.return_value
    ordered.values_list.return_value = pairs
    monkeypatch.setattr(TraceOverlay.objects, "filter", lookup)
    return lookup


@pytest.mark.parametrize("bookmarked", [True, False])
@pytest.mark.parametrize("col_type", ["", "NORMAL", "SYSTEM_METRIC"])
def test_ask_count_and_pick_apply_bookmarks(
    monkeypatch: pytest.MonkeyPatch, bookmarked: bool, col_type: str
) -> None:
    bookmark = {
        **BOOKMARK,
        "filter_config": {**BOOKMARK["filter_config"], "col_type": col_type},
    }
    pairs = [(PROJECT, "marked")] if bookmarked else []
    lookup = _bookmarks(monkeypatch, pairs)
    spans = [("marked", "first"), ("other", "second")]
    statements: list[str] = []

    def read(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        statements.append(sql)
        if bookmarked:
            assert "AND trace_id IN %(bookmarked_traces)s" in sql
            assert params["bookmarked_traces"] == ("marked",)
        else:
            assert "AND 0" in sql
            assert "bookmarked_traces" not in params
        chosen = [
            {"rid": span, "h": 7}
            for trace, span in spans
            if trace in params.get("bookmarked_traces", ())
        ]
        if "count() AS total" in sql:
            return [{"total": len(chosen)}]
        assert "cityHash64" in sql
        return chosen

    monkeypatch.setattr(instant_eval_rows, "_ch", read)
    population = instant_eval_rows.count_population(PROJECT, "spans", [bookmark])
    assert population.count == int(bookmarked)
    assert bookmark in population.filters
    assert all("_bookmarked_trace_keys" not in item for item in population.filters)
    picked = instant_eval_rows.pick_rows(
        PROJECT, "spans", population.filters, n=10, after=None
    )
    assert picked == ([("first", 7)] if bookmarked else [])
    assert len(statements) == 2
    # The page and count share one lookup. The pick gets its own.
    assert lookup.call_count == 2
    lookup.assert_called_with(project_id__in=[PROJECT], bookmarked=True, deleted=False)


def test_each_query_matches_both_project_and_trace_and_keeps_other_filters(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _bookmarks(monkeypatch, [(PROJECT, "shared"), (OTHER, "different")])
    status = {
        "column_id": "status",
        "filter_config": {
            "filter_type": "text",
            "filter_op": "equals",
            "filter_value": "ERROR",
        },
    }
    builder = SpanListQueryBuilderV2(
        project_ids=[PROJECT, OTHER], filters=[BOOKMARK, status]
    )
    for build in (builder.build, builder.build_count_query, builder.build_id_query):
        sql, params = build()
        assert (
            "concat(toString(project_id), ':', trace_id) IN %(bookmarked_traces)s"
            in sql
        )
        assert params["bookmarked_traces"] == (
            f"{PROJECT}:shared",
            f"{OTHER}:different",
        )
        assert "error" in params.values()
        assert "status" in sql


def test_empty_bookmarks_finish_a_long_cursor_page_without_a_scan(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _bookmarks(monkeypatch, [])
    window = {
        "column_id": "created_at",
        "filter_config": {
            "filter_type": "datetime",
            "filter_op": "between",
            "filter_value": ["2026-09-01T00:00:00Z", "2026-10-01T00:00:00Z"],
        },
    }
    filters = [window, BOOKMARK]
    builder = SpanListQueryBuilderV2(
        project_id=PROJECT, filters=filters, bounded_internal_scan=True
    )
    analytics = MagicMock()
    page = read_bounded_filter_page(
        builder=builder,
        analytics=analytics,
        filters=filters,
        key_field="id",
        page_number=0,
        page_size=25,
        include_incomplete_rows=True,
        bounded_continuation=True,
    )
    assert page.complete and not page.has_more and not page.rows
    assert page.query_count == 0
    analytics.execute_ch_query.assert_not_called()


@pytest.mark.parametrize("size", [1001, 5001])
def test_large_sets_externalize_only_the_newest_bookmarks(
    monkeypatch: pytest.MonkeyPatch, size: int
) -> None:
    pairs = [(PROJECT, str(UUID(int=i))) for i in range(1, size + 1)]
    lookup = _bookmarks(monkeypatch, pairs)
    builder = SpanListQueryBuilderV2(project_id=PROJECT, filters=[BOOKMARK])
    lookup.return_value.order_by.assert_called_once_with(
        "-updated_at", "project_id", "trace_id"
    )
    assert builder.bookmark_filter_truncated is (size > 5000)
    expected = [trace for _, trace in pairs[:5000]]
    start, end = builder.parse_time_range(builder.filters)
    for query in (
        builder.build_filter_seed_page(slice_start=start, slice_end=end, limit=25),
        builder.build(),
        builder.build_count_query(),
        builder.build_id_query(),
        builder.build_filter_match_query(["candidate"]),
    ):
        sql, params, tables = externalize_id_sets(*query)
        (table,) = tables
        assert f"IN (SELECT id FROM {table['name']})" in sql
        assert [row["id"] for row in table["data"]] == expected
        assert not any(name.startswith("bookmarked_") for name in params)


def test_panel_bookmarks_scope_the_list_and_live_task_classifier(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _bookmarks(monkeypatch, [(PROJECT, "marked")])
    panel = {
        **BOOKMARK,
        "filter_config": {**BOOKMARK["filter_config"], "col_type": "SYSTEM_METRIC"},
    }
    listing = SpanListQueryBuilderV2(project_id=PROJECT, filters=[panel])
    sql, params = listing.build()
    assert "trace_id IN %(bookmarked_traces)s" in sql
    assert params["bookmarked_traces"] == ("marked",)

    filters = _task_ui_filters({"filters": [panel]}, row_type="spans")
    live = SpanListQueryBuilderV2(
        project_id=PROJECT,
        filters=filters,
        bounded_internal_scan=True,
        bounded_identity_only=True,
    )
    assert live.supports_bounded_filter_scan()
    sql, params = live.build_filter_match_query(
        ["candidate"], candidate_full_state=True
    )
    assert "latest_trace_id IN %(bookmarked_traces_0)s" in sql
    assert params["bookmarked_traces_0"] == ("marked",)
    assert "_bookmarked_trace_keys" not in panel


def test_bookmarks_cannot_fall_back_to_an_unfiltered_query(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with pytest.raises(UnsupportedFilterShapeError, match="require a project"):
        SpanListQueryBuilderV2(filters=[BOOKMARK])
    invalid = {"column_id": "trace_bookmarked"}
    with pytest.raises(instant_eval_rows.PopulationUnavailable):
        instant_eval_rows.count_population(PROJECT, "spans", [invalid])
    with pytest.raises(UnsupportedFilterShapeError):
        instant_eval_rows.pick_rows(PROJECT, "spans", [invalid], n=1, after=None)
    negative = {
        **BOOKMARK,
        "filter_config": {**BOOKMARK["filter_config"], "filter_value": False},
    }
    with pytest.raises(UnsupportedFilterShapeError):
        SpanListQueryBuilderV2(project_id=PROJECT, filters=[negative])

    _bookmarks(monkeypatch, [(PROJECT, "marked")])
    builder = SpanListQueryBuilderV2(project_id=PROJECT, filters=[BOOKMARK])
    del builder.filters[0]["_bookmarked_trace_keys"]
    for build in (builder.build, builder.build_count_query, builder.build_id_query):
        with pytest.raises(ValueError):
            build()
