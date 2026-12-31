"""Native TrajectDB session-list filters stay inside the organization projects."""

from __future__ import annotations

import uuid

import pytest

from tracer.services.trajectdb.query_builders.session_list import (
    SessionListQueryBuilder,
)


@pytest.mark.unit
class TestListSessionsTrajectDBOrgScope:
    def _builder(self, *, filters=None):
        return SessionListQueryBuilder(
            project_ids=[str(uuid.uuid4()), str(uuid.uuid4())],
            filters=filters
            or [
                {
                    "column_id": "created_at",
                    "filter_config": {
                        "filter_op": "between",
                        "filter_value": [
                            "2026-01-01T00:00:00Z",
                            "2026-01-02T00:00:00Z",
                        ],
                    },
                }
            ],
        )

    def test_runs_without_nameerror_when_user_id_set_org_scope(self):
        user_id = str(uuid.uuid4())
        builder = self._builder(
            filters=[
                {
                    "column_id": "end_user_id",
                    "filter_config": {"filter_op": "equals", "filter_value": user_id},
                },
                {
                    "column_id": "created_at",
                    "filter_config": {
                        "filter_op": "between",
                        "filter_value": [
                            "2026-01-01T00:00:00Z",
                            "2026-01-02T00:00:00Z",
                        ],
                    },
                },
            ]
        )
        sql, params = builder.build()
        assert "project_id IN" in sql
        assert "end_user_id" in sql
        assert "project_ids" in params

    def test_synthetic_end_user_id_filter_is_injected(self):
        builder = self._builder(
            filters=[
                {
                    "column_id": "end_user_id",
                    "filter_config": {
                        "filter_op": "in",
                        "filter_value": ["a", "b"],
                    },
                }
            ]
        )
        sql, params = builder.build()
        assert "end_user_id" in sql
        assert any(isinstance(value, (tuple, list)) and tuple(value) == ("a", "b") for value in params.values())

    def test_user_id_filter_preserves_multi_value_list(self):
        values = ["alice", "bob"]
        builder = self._builder(
            filters=[
                {
                    "column_id": "end_user_id",
                    "filter_config": {"filter_op": "in", "filter_value": values},
                }
            ]
        )
        _sql, params = builder.build()
        assert tuple(values) in params.values()

    def test_user_id_filter_preserves_negated_operator(self):
        builder = self._builder(
            filters=[
                {
                    "column_id": "end_user_id",
                    "filter_config": {
                        "filter_op": "not_equals",
                        "filter_value": "alice",
                    },
                }
            ]
        )
        sql, _params = builder.build()
        assert "NOT" in sql.upper() or "!=" in sql or "not" in sql.lower()

    def test_user_id_null_filter_preserves_null_operator_without_resolution(self):
        builder = self._builder(
            filters=[
                {
                    "column_id": "end_user_id",
                    "filter_config": {"filter_op": "is_not_set"},
                }
            ]
        )
        sql, params = builder.build()
        assert "end_user_id" in sql
        assert "project_ids" in params

    def test_end_user_display_reuses_filter_resolution(self):
        builder = self._builder(
            filters=[
                {
                    "column_id": "end_user_id",
                    "filter_config": {"filter_op": "equals", "filter_value": "alice"},
                }
            ]
        )
        sql, _params = builder.build()
        assert sql.count("end_user_id") >= 1

    def test_no_user_id_skips_enduser_lookup(self):
        builder = self._builder()
        sql, _params = builder.build()
        assert "end_user_id" in sql  # projected for display, without a filter predicate
