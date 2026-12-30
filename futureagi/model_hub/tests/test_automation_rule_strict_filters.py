"""Tests for fail-loud strict filter translation in automation rule dispatch."""

from __future__ import annotations



from tracer.services.trajectdb.query_builders.filters import (
    ClickHouseFilterBuilderV2,
)

UNSUPPORTED_FILTER = {
    "column_id": "nonexistent_custom_column",
    "filter_config": {
        "col_type": "ANNOTATION",
        "filter_type": "annotator",
        "filter_op": "equals",
        "filter_value": "not-a-valid-uuid",
    },
}


class TestStrictFilterTranslation:


    def test_valid_filter_with_datetime_clause_passes_strict_mode(self):
        fb = ClickHouseFilterBuilderV2(table="spans")
        filters = [
            {
                "column_id": "created_at",
                "filter_config": {
                    "col_type": "SYSTEM_METRIC",
                    "filter_type": "datetime",
                    "filter_op": "gte",
                    "filter_value": "2026-01-01T00:00:00Z",
                },
            },
            {
                "column_id": "status",
                "filter_config": {
                    "col_type": "SYSTEM_METRIC",
                    "filter_type": "text",
                    "filter_op": "equals",
                    "filter_value": "OK",
                },
            },
        ]

        where, params = fb.translate(filters, strict=True)
        assert where
        assert params


