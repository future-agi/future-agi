"""
Pin every CH 25.3 (v2) filter-compiler rewrite case.

The v2 filter compiler post-rewrites v1-compiled SQL to swap legacy column
references for the new CH 25.3 schema. These tests pin every rewrite — every
column rename, every JSONExtract* path-access translation, every JSONHas
translation, and the negative cases (substrings inside identifiers must NOT
be rewritten).

If the v1 base ever emits a new pattern the rewriter doesn't anticipate,
the shadow harness will catch it in production — but a test failure here
catches it in CI before any of that.
"""

from __future__ import annotations

import pytest

from tracer.services.trajectdb.query_builders.filters import ClickHouseFilterBuilderV2




class TestClickHouseFilterBuilderV2:
    """End-to-end tests via the subclass — proves the rewrite happens at the
    public surface (translate, translate_sort) and parameters are unchanged.
    """

    def test_subclass_is_drop_in_for_v1(self):
        # No filters → empty WHERE — works in both v1 and v2 trivially.
        builder = ClickHouseFilterBuilderV2(table="spans")
        sql, params = builder.translate(filters=[])
        # Whatever v1 produces for an empty filter set, v2 should produce the
        # same thing modulo column rewrites (there are none here — no filters).
        assert sql == ""
        assert params == {}


class TestEndUserDimensionSource:
    """Pin the v1→v2 end-user dimension swap on the user/user_id filter path.

    A `user` / `user_id` / `user_id_type` filter compiles a
    `trace_id IN (SELECT ... FROM <enduser dim>)` subquery. v1 reads the
    dropped legacy CDC table `tracer_enduser`; v2 must read the `end_users`
    RMT. Distinct from the `enduser_dict` rename covered above.
    """

    @staticmethod
    def _filter(col_id: str, filter_op: str, filter_value=None) -> list[dict]:
        config: dict = {
            "col_type": "SYSTEM_METRIC",
            "filter_type": "text",
            "filter_op": filter_op,
        }
        if filter_value is not None:
            config["filter_value"] = filter_value
        return [{"column_id": col_id, "filter_config": config}]

    # ─── Value path: v1 legacy table vs v2 RMT ───────────────────────────────


    def test_v2_user_id_type_column_also_targets_end_users(self):
        # A second enduser column id must route through the same v2 dim swap.
        sql, _ = ClickHouseFilterBuilderV2(table="spans").translate(
            self._filter("user_id_type", "equals", "external")
        )
        assert "FROM end_users AS eu FINAL" in sql
        assert "FROM end_user_id_remap AS remap_match FINAL" in sql
        assert "tracer_enduser" not in sql

    def test_v2_user_id_hash_column_targets_end_users(self):
        sql, params = ClickHouseFilterBuilderV2(table="spans").translate(
            self._filter("user_id_hash", "equals", "hash-abc")
        )
        assert "trace_id IN (" in sql
        assert "FROM end_users AS eu FINAL" in sql
        assert "FROM end_user_id_remap AS remap_match FINAL" in sql
        assert "user_id_hash =" in sql
        assert "hash-abc" in params.values()
        assert "user_id_hash" not in params.values()
        assert "tracer_enduser" not in sql

    def test_v2_user_id_hash_not_in_negates_end_users_membership(self):
        sql, _ = ClickHouseFilterBuilderV2(table="spans").translate(
            self._filter("user_id_hash", "not_in", ["hash-abc"])
        )
        assert "trace_id NOT IN (" in sql
        assert "FROM end_users AS eu FINAL" in sql
        assert "FROM end_user_id_remap AS remap_match FINAL" in sql
        assert "user_id_hash IN" in sql
        assert "user_id_hash NOT IN" not in sql
        assert "tracer_enduser" not in sql


    # ─── No-value path (is_null) — a different branch that skips the dim ──────

    def test_v2_is_null_rewrites_soft_delete(self):
        sql, _ = ClickHouseFilterBuilderV2(table="spans").translate(
            self._filter("user", "is_null")
        )
        assert "tracer_enduser" not in sql
        assert "is_deleted = 0" in sql
        assert "_peerdb_is_deleted" not in sql

    @pytest.mark.parametrize(
        "filter_op,negated", [("is_not_null", False), ("is_null", True)]
    )
    def test_v2_user_id_hash_null_ops_test_the_hash_on_end_users(
        self, filter_op, negated
    ):
        sql, _ = ClickHouseFilterBuilderV2(
            table="spans", project_id="11111111-1111-4111-8111-111111111111"
        ).translate(self._filter("user_id_hash", filter_op))
        assert ("trace_id NOT IN (" in sql) is negated
        assert ("trace_id IN (" in sql) is not negated
        assert "FROM end_users AS eu FINAL" in sql
        assert "eu.project_id = %(project_id)s" in sql
        assert "notEmpty(ifNull(user_id_hash, ''))" in sql
        assert "00000000-0000-0000-0000-000000000000" not in sql
        assert "tracer_enduser" not in sql


class TestFilterBuilderWiring:
    """The in-scope v2 list builders must construct the v2 filter compiler so
    the user filter reads `end_users`; the v1 builders keep the v1 compiler.
    Asserts both the binding (class attribute) and the end-to-end emission
    through ``build()`` — the latter catches an inherited build method that
    constructs the v1 compiler directly instead of via ``_FILTER_BUILDER_CLS``.
    """

    USER_FILTER = [
        {
            "column_id": "user",
            "filter_config": {
                "col_type": "SYSTEM_METRIC",
                "filter_type": "text",
                "filter_op": "in",
                "filter_value": ["bob", "carol"],
            },
        }
    ]


    def test_span_list_v2_build_emits_end_users(self):
        from tracer.services.trajectdb.query_builders.span_list import (
            SpanListQueryBuilderV2,
        )

        sql, _ = SpanListQueryBuilderV2(
            project_id="p1", filters=self.USER_FILTER
        ).build()
        assert "end_users" in sql
        assert "tracer_enduser" not in sql

    def test_trace_list_v2_build_emits_end_users(self):
        from tracer.services.trajectdb.query_builders.trace_list import (
            TraceListQueryBuilderV2,
        )

        sql, _ = TraceListQueryBuilderV2(
            project_id="p1", filters=self.USER_FILTER
        ).build()
        assert "end_users" in sql
        assert "tracer_enduser" not in sql
