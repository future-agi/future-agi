"""Multi-project trace-mode system-metric filters correlate (project_id, trace_id)."""

from datetime import timedelta
from typing import Any

import pytest

from tracer.services.clickhouse.query_builders.filters import ClickHouseFilterBuilder
from tracer.services.clickhouse.v2.query_builders.filters import (
    ClickHouseFilterBuilderV2,
)
from tracer.services.clickhouse.v2.query_builders.trace_list import (
    TraceListQueryBuilderV2,
)
from tracer.tests.test_trace_root_physical_replay import NOW, execute, physical_row

pytestmark = pytest.mark.unit

PROJECT_A = "11111111-1111-4111-8111-111111111111"
PROJECT_B = "22222222-2222-4222-8222-222222222222"
SHARED_TRACE_ID = "shared-trace-id"
FILTER_BUILDERS = [ClickHouseFilterBuilder, ClickHouseFilterBuilderV2]


@pytest.fixture(autouse=True, scope="session")
def _drop_legacy_ch_spans_mvs():
    yield


@pytest.fixture(autouse=True, scope="session")
def _ensure_test_score_tenant_column():
    yield


@pytest.fixture(scope="module")
def engine():
    return pytest.importorskip("chdb")


def _time_filter() -> dict[str, Any]:
    return {
        "column_id": "created_at",
        "filter_config": {
            "col_type": "SYSTEM_METRIC",
            "filter_type": "datetime",
            "filter_op": "between",
            "filter_value": [NOW - timedelta(days=7), NOW],
        },
    }


def _name_filter(
    value: str,
    *,
    column_id: str = "name",
    filter_op: str = "equals",
) -> dict[str, Any]:
    return {
        "column_id": column_id,
        "filter_config": {
            "col_type": "SYSTEM_METRIC",
            "filter_type": "text",
            "filter_op": filter_op,
            "filter_value": value,
        },
    }


@pytest.mark.parametrize("builder_cls", FILTER_BUILDERS)
def test_multi_project_trace_name_filter_correlates_project_and_trace_id(
    builder_cls: type[ClickHouseFilterBuilder],
) -> None:
    builder = builder_cls(
        project_ids=[PROJECT_A, PROJECT_B],
        query_mode=builder_cls.QUERY_MODE_TRACE,
    )
    where, params = builder.translate([_name_filter("Checkout Root")])

    expected = (
        "(project_id, trace_id) IN ("
        "SELECT project_id, trace_id FROM spans "
        "WHERE project_id IN %(project_ids)s"
    )
    assert expected in where
    assert "parent_span_id IS NULL OR parent_span_id = ''" in where
    assert "lowerUTF8(toString(name)) = " in where
    assert tuple(params.values()) == ("checkout root",)


@pytest.mark.parametrize("builder_cls", FILTER_BUILDERS)
def test_single_project_trace_name_filter_keeps_trace_id_membership(
    builder_cls: type[ClickHouseFilterBuilder],
) -> None:
    builder = builder_cls(
        project_id=PROJECT_A,
        query_mode=builder_cls.QUERY_MODE_TRACE,
    )
    where, params = builder.translate([_name_filter("Checkout Root")])

    expected = (
        "trace_id IN (SELECT trace_id FROM spans WHERE project_id = %(project_id)s"
    )
    assert expected in where
    assert "(project_id, trace_id) IN" not in where
    assert "parent_span_id IS NULL OR parent_span_id = ''" in where
    assert tuple(params.values()) == ("checkout root",)


def test_multi_project_trace_name_filter_matches_only_owning_project_on_chdb(
    engine: Any,
) -> None:
    rows = [
        physical_row(
            project_id=PROJECT_A,
            trace_id=SHARED_TRACE_ID,
            id="root-a",
            parent_span_id="",
            name="target-root",
            start_time=NOW - timedelta(minutes=2),
        ),
        physical_row(
            project_id=PROJECT_B,
            trace_id=SHARED_TRACE_ID,
            id="root-b",
            parent_span_id="",
            name="other-root",
            start_time=NOW - timedelta(minutes=3),
        ),
        # A child span in project B with the target name still must not admit
        # project B's trace under a root-only trace name filter.
        physical_row(
            project_id=PROJECT_B,
            trace_id=SHARED_TRACE_ID,
            id="child-b",
            parent_span_id="root-b",
            name="target-root",
            start_time=NOW - timedelta(minutes=3),
        ),
        physical_row(
            project_id=PROJECT_B,
            trace_id="project-b-only",
            id="root-b-own",
            parent_span_id="",
            name="target-root",
            start_time=NOW - timedelta(minutes=4),
        ),
    ]

    target_builder = TraceListQueryBuilderV2(
        project_ids=[PROJECT_A, PROJECT_B],
        filters=[_time_filter(), _name_filter("target-root")],
    )
    target_rows = execute(engine, target_builder, rows, target_builder.build())
    target_count_sql = target_builder.build_count_query(exact=True)
    target_count = execute(engine, target_builder, rows, target_count_sql)

    assert [(row["project_id"], row["trace_id"]) for row in target_rows] == [
        (PROJECT_A, SHARED_TRACE_ID),
        (PROJECT_B, "project-b-only"),
    ]
    assert int(target_count[0]["total"]) == 2

    other_builder = TraceListQueryBuilderV2(
        project_ids=[PROJECT_A, PROJECT_B],
        filters=[_time_filter(), _name_filter("other-root")],
    )
    other_rows = execute(engine, other_builder, rows, other_builder.build())
    other_count_sql = other_builder.build_count_query(exact=True)
    other_count = execute(engine, other_builder, rows, other_count_sql)

    assert [(row["project_id"], row["trace_id"]) for row in other_rows] == [
        (PROJECT_B, SHARED_TRACE_ID),
    ]
    assert int(other_count[0]["total"]) == 1


def test_multi_project_span_name_filter_matches_only_owning_project_on_chdb(
    engine: Any,
) -> None:
    rows = [
        physical_row(
            project_id=PROJECT_A,
            trace_id=SHARED_TRACE_ID,
            id="root-a",
            parent_span_id="",
            name="root-a",
            start_time=NOW - timedelta(minutes=2),
        ),
        physical_row(
            project_id=PROJECT_A,
            trace_id=SHARED_TRACE_ID,
            id="child-a",
            parent_span_id="root-a",
            name="special-child",
            start_time=NOW - timedelta(minutes=2),
        ),
        physical_row(
            project_id=PROJECT_B,
            trace_id=SHARED_TRACE_ID,
            id="root-b",
            parent_span_id="",
            name="root-b",
            start_time=NOW - timedelta(minutes=3),
        ),
        physical_row(
            project_id=PROJECT_B,
            trace_id=SHARED_TRACE_ID,
            id="child-b",
            parent_span_id="root-b",
            name="ordinary-child",
            start_time=NOW - timedelta(minutes=3),
        ),
    ]

    builder = TraceListQueryBuilderV2(
        project_ids=[PROJECT_A, PROJECT_B],
        filters=[_time_filter(), _name_filter("special-child", column_id="span_name")],
    )
    page_rows = execute(engine, builder, rows, builder.build())
    count_sql = builder.build_count_query(exact=True)
    count_rows = execute(engine, builder, rows, count_sql)

    assert [(row["project_id"], row["trace_id"]) for row in page_rows] == [
        (PROJECT_A, SHARED_TRACE_ID),
    ]
    assert int(count_rows[0]["total"]) == 1
