"""
Regression pins for the whale-tenant attribute-filter timeout (2026-07-24).

A SPAN_ATTRIBUTE filter (`customer_id = 26065846`) on the trace list made
every query 400 with CH Code 159: the `trace_id IN (SELECT … FROM spans …)`
membership subquery scanned the project's ENTIRE span history (157M+ rows,
19+ GiB of attrs maps) inside the 10s execution budget.

Two distinct emitters were at fault:

1. The v2 filter compiler bounded the subquery on ``created_at`` — correct
   for the v1 table (partitioned by ``toYYYYMM(created_at)``) but a no-op on
   the CH25 table, which is partitioned by ``toDate(start_time)`` with
   ``toStartOfHour(start_time)`` in the primary key and no index at all on
   ``created_at``.

2. ``TimeSeriesQueryBuilder`` built its filter compiler with no project and
   no date scope, so the graph query's subquery was a full cross-tenant
   table scan (``WHERE 1 = 1 AND … mapContains(attrs_number, …)``).
"""

from __future__ import annotations


from tracer.services.trajectdb.query_builders.trace_list import TraceListQueryBuilderV2

PROJECT_ID = "11111111-1111-1111-1111-111111111111"

DATETIME_FILTER = {
    "column_id": "created_at",
    "filter_config": {
        "filter_type": "datetime",
        "filter_op": "between",
        "filter_value": ["2026-06-24T17:23:59.000Z", "2026-07-24T18:30:00.000Z"],
    },
}

SPAN_ATTR_FILTER = {
    "column_id": "customer_id",
    "filter_config": {
        "col_type": "SPAN_ATTRIBUTE",
        "filter_type": "number",
        "filter_op": "equals",
        "filter_value": 26065846,
    },
}


def _membership_subquery(sql: str) -> str:
    """Return the balanced text of the ``trace_id IN (...)`` subquery only,
    so negative assertions can't accidentally match outer WHERE clauses."""
    marker = "trace_id IN ("
    assert marker in sql, f"no membership subquery emitted:\n{sql}"
    start = sql.index(marker) + len(marker)
    depth = 1
    for i in range(start, len(sql)):
        if sql[i] == "(":
            depth += 1
        elif sql[i] == ")":
            depth -= 1
            if depth == 0:
                return sql[start:i]
    raise AssertionError(f"unbalanced membership subquery:\n{sql}")


STR_EQ_FILTER = {
    "column_id": "session_name",
    "filter_config": {
        "col_type": "SPAN_ATTRIBUTE",
        "filter_type": "text",
        "filter_op": "equals",
        "filter_value": "Checkout Flow",
    },
}


def _v2_sql(attr_filter):
    builder = TraceListQueryBuilderV2(
        project_id=PROJECT_ID,
        page_number=0,
        page_size=10,
        filters=[DATETIME_FILTER, attr_filter],
        sort_params=[],
        eval_config_ids=[],
        annotation_label_ids=[],
    )
    return builder.build()


def _with_op(op, value):
    f = {
        "column_id": "session_name",
        "filter_config": dict(STR_EQ_FILTER["filter_config"]),
    }
    f["filter_config"]["filter_op"] = op
    f["filter_config"]["filter_value"] = value
    return f


class TestUnicodeSafeStringEquality:
    """Text equality/IN must preserve the lowerUTF8 public contract."""


    def test_not_equals_has_no_companion(self):
        sql, _ = _v2_sql(_with_op("not_equals", "Checkout Flow"))
        assert "arrayMap(x -> lower(x)" not in sql

    def test_contains_has_no_companion(self):
        sql, _ = _v2_sql(_with_op("contains", "heckout"))
        assert "arrayMap(x -> lower(x)" not in sql

    def test_number_equality_unchanged(self):
        sql, _ = _v2_sql(SPAN_ATTR_FILTER)
        assert "arrayMap(x -> lower(x)" not in sql

