"""Row 62 r2: status filter on the legacy Nullable column, error_type case.

1. The legacy CDC spans table stores ``status_message`` as
   ``Nullable(String)``. ``not_contains`` must keep spans with no message
   instead of dropping them through a NULL comparison.
2. ``error_type`` (the ``error.type`` span attribute) matches case-insensitively
   like ``status_message`` for equality, membership and substring operations.

Engine cases run offline in chDB (no server, no network).
"""

from __future__ import annotations

import json

import pytest
from clickhouse_connect.driver.binding import finalize_query

from tracer.services.clickhouse.query_builders.filters import (
    ClickHouseFilterBuilder,
    build_literal_text_predicate,
)
from tracer.services.clickhouse.query_builders.latest_filter_predicates import (
    compile_span_filter_plans,
    compile_trace_filter_plans,
)
from tracer.services.clickhouse.v2.query_builders.filters import (
    ClickHouseFilterBuilderV2,
)

pytestmark = pytest.mark.unit

PROJECT = "00000000-0000-4000-8000-000000000002"


def _leaf(col_id, op, value):
    return {
        "column_id": col_id,
        "filter_config": {
            "col_type": "SYSTEM_METRIC",
            "filter_type": "text",
            "filter_op": op,
            "filter_value": value,
        },
    }


# ---------------------------------------------------------------------------
# 1. Nullable legacy column
# ---------------------------------------------------------------------------


class TestLiteralTextPredicateNullSafety:
    @pytest.mark.parametrize(
        "op", ["contains", "not_contains", "starts_with", "ends_with"]
    )
    @pytest.mark.parametrize("case_insensitive", [True, False])
    def test_haystack_is_null_safe_when_requested(self, op, case_insensitive):
        sql = build_literal_text_predicate(
            "status_message",
            "p",
            op,
            case_insensitive=case_insensitive,
            null_as_empty=True,
        )
        assert "ifNull(toString(status_message), '')" in sql

    def test_default_shape_is_unchanged_for_non_null_columns(self):
        sql = build_literal_text_predicate(
            "name", "p", "not_contains", case_insensitive=True
        )
        assert (
            sql
            == "positionUTF8(lowerUTF8(toString(name)), lowerUTF8(toString(%(p)s))) = 0"
        )

    @pytest.mark.parametrize(
        "builder", [ClickHouseFilterBuilder, ClickHouseFilterBuilderV2]
    )
    def test_builders_emit_null_safe_not_contains(self, builder):
        sql, params = builder(query_mode="span", project_id=PROJECT).translate(
            [_leaf("status_message", "not_contains", "timeout")]
        )
        assert "ifNull(toString(status_message), '')" in sql
        assert params and "timeout" in params.values()


@pytest.fixture(scope="module")
def chdb_session():
    pytest.importorskip("chdb", reason="explicit offline chDB runtime required")
    from chdb import session as chs

    sess = chs.Session()
    sess.query("CREATE DATABASE IF NOT EXISTS row62r2 ENGINE = Memory")
    sess.query("USE row62r2")
    # Legacy CDC shape: Nullable status_message, span_attr_str map.
    sess.query(
        "CREATE TABLE spans ("
        "id String, project_id String, status_message Nullable(String), "
        "span_attr_str Map(String, String)"
        ") ENGINE = Memory"
    )
    rows = [
        ("null-msg", None, {}),
        ("empty-msg", "", {}),
        ("timeout", "Upstream TIMEOUT", {"error.type": "TimeoutError"}),
        ("rate", "rate limit exceeded", {"error.type": "RateLimitError"}),
    ]
    for span_id, message, attrs in rows:
        sess.query(
            finalize_query(
                "INSERT INTO spans VALUES (%(id)s, %(project)s, %(message)s, "
                "CAST(mapFromArrays(%(keys)s, %(values)s), 'Map(String, String)'))",
                {
                    "id": span_id,
                    "project": PROJECT,
                    "message": message,
                    "keys": list(attrs),
                    "values": list(attrs.values()),
                },
            )
        )
    yield sess
    sess.close()


def _run_legacy(sess, filters):
    predicate, params = ClickHouseFilterBuilder(
        query_mode="span", project_id=PROJECT
    ).translate(filters)
    params = {**params, "project_id": PROJECT}
    query = (
        "SELECT id AS k FROM spans WHERE project_id = %(project_id)s "
        f"AND {predicate} ORDER BY k"
    )
    result = sess.query(finalize_query(query, params), "JSON")
    return [row["k"] for row in json.loads(str(result))["data"]]


class TestLegacyNullableColumnExecution:
    def test_not_contains_keeps_spans_without_message(self, chdb_session):
        assert _run_legacy(
            chdb_session, [_leaf("status_message", "not_contains", "timeout")]
        ) == ["empty-msg", "null-msg", "rate"]

    def test_contains_still_matches_case_insensitively(self, chdb_session):
        assert _run_legacy(
            chdb_session, [_leaf("status_message", "contains", "timeout")]
        ) == ["timeout"]


# ---------------------------------------------------------------------------
# 2. error_type is case-insensitive like status_message
# ---------------------------------------------------------------------------


class TestErrorTypeCaseInsensitive:
    @pytest.mark.parametrize(
        "op,value",
        [("equals", "timeouterror"), ("in", ["timeouterror"]), ("contains", "TIMEOUT")],
    )
    def test_legacy_engine_matches_any_case(self, chdb_session, op, value):
        assert _run_legacy(chdb_session, [_leaf("error_type", op, value)]) == [
            "timeout"
        ]

    @pytest.mark.parametrize(
        "builder", [ClickHouseFilterBuilder, ClickHouseFilterBuilderV2]
    )
    @pytest.mark.parametrize("mode", ["span", "trace"])
    def test_builders_fold_case_for_membership(self, builder, mode):
        sql, params = builder(query_mode=mode, project_id=PROJECT).translate(
            [_leaf("error_type", "in", ["TimeoutError"])]
        )
        assert "lowerUTF8(" in sql
        assert ("timeouterror",) in params.values()

    @pytest.mark.parametrize(
        "compile_plans", [compile_span_filter_plans, compile_trace_filter_plans]
    )
    def test_latest_plans_fold_case_for_membership(self, compile_plans):
        plan = compile_plans([_leaf("error_type", "in", ["TimeoutError"])])[0]
        rendered = plan.predicate + " " + " ".join(plan.aggregates)
        assert "lowerUTF8(" in rendered
        assert ("timeouterror",) in plan.params.values()


# ---------------------------------------------------------------------------
# 3. Lens r2: NULL-safe on every read path and for negated equality/membership
# ---------------------------------------------------------------------------


class TestNullSafeEveryPath:
    @pytest.mark.parametrize(
        "compile_plans", [compile_span_filter_plans, compile_trace_filter_plans]
    )
    @pytest.mark.parametrize(
        "op,value",
        [
            ("not_contains", "timeout"),
            ("not_equals", "timeout"),
            ("not_in", ["timeout"]),
        ],
    )
    def test_latest_plans_are_null_safe_on_status_message(
        self, compile_plans, op, value
    ):
        plan = compile_plans([_leaf("status_message", op, value)])[0]
        assert "ifNull(toString(" in plan.predicate, plan.predicate
        assert "ifNull(toString(status_message), '')" in plan.seed_predicate, (
            plan.seed_predicate
        )

    @pytest.mark.parametrize(
        "builder", [ClickHouseFilterBuilder, ClickHouseFilterBuilderV2]
    )
    @pytest.mark.parametrize(
        "op,value", [("not_equals", "timeout"), ("not_in", ["timeout"])]
    )
    def test_builders_emit_null_safe_negations(self, builder, op, value):
        sql, _ = builder(query_mode="span", project_id=PROJECT).translate(
            [_leaf("status_message", op, value)]
        )
        assert "ifNull(toString(status_message), '')" in sql, sql

    @pytest.mark.parametrize(
        "op,value", [("not_equals", "timeout"), ("not_in", ["timeout"])]
    )
    def test_legacy_negations_keep_spans_without_message(
        self, chdb_session, op, value
    ):
        got = _run_legacy(chdb_session, [_leaf("status_message", op, value)])
        assert "null-msg" in got and "empty-msg" in got, got
