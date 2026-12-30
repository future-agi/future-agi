"""Complete positive session candidates: native SQL and real list dispatch.

The independent QA oracle uses its own FINAL population and compiler. Native
fixtures are local RMTs; the reduced chdb engine cannot qualify Unicode text.
"""

import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest import mock
from uuid import UUID

import pytest

from tracer.services.trajectdb.query_builders.session_list import (
    SessionListQueryBuilderV2,
)

pytestmark = pytest.mark.unit
PROJECT, OTHER, USER = (str(UUID(int=i)) for i in (1, 2, 3))
START = datetime(2026, 8, 1, 12, 30, 0, 123456, tzinfo=UTC)


def leaf(key="key", value=1, kind="number", op="equals", source="SPAN_ATTRIBUTE"):
    return {
        "column_id": key,
        "filter_config": {
            "col_type": source,
            "filter_type": kind,
            "filter_op": op,
            "filter_value": value,
        },
    }


def builder(*filters, cls=SessionListQueryBuilderV2, org=False, days=7, size=2):
    return cls(
        **({"project_ids": [PROJECT, OTHER]} if org else {"project_id": PROJECT}),
        filters=[
            leaf(
                "created_at",
                [START, START + timedelta(days=days)],
                "datetime",
                "between",
                "SYSTEM_METRIC",
            ),
            *filters,
        ],
        page_size=size,
        bounded_internal_scan=True,
    )


@pytest.fixture
def engine(tmp_path, record_property):
    pytest.importorskip("chdb", reason="explicit isolated native engine required")
    qa_dir = Path(__file__).resolve().parents[3] / "scripts/qa"
    with mock.patch.object(sys, "path", [str(qa_dir), *sys.path]):
        import test_observe_session_reference as independent
    local = independent.LocalRMT(tmp_path / "positive-session-rmt")
    local.oracle = independent.reference.reference_session_pages
    local.execute(
        "ALTER TABLE spans ADD COLUMN end_user_id Nullable(UUID), ADD COLUMN input String DEFAULT '',"
        # The reduced RMT also needs the native member-accounting columns.
        # Empty names and zero token components leave the seeded cost/token
        # oracles unchanged; no row becomes a repeated source summary.
        " ADD COLUMN name String DEFAULT '',"
        " ADD COLUMN prompt_tokens Int32 DEFAULT 0,"
        " ADD COLUMN completion_tokens Int32 DEFAULT 0,"
        " ADD COLUMN attributes_extra String DEFAULT '{}',"
        # The page hydration tests the resource paths for its mark flag, as in
        # schema/002_spans_v2.sql.
        " ADD COLUMN resource_attrs JSON(max_dynamic_paths=512),"
        # Materialized as in schema/002_spans_v2.sql; the session page's member
        # pass reads it instead of the content.
        " ADD COLUMN input_length UInt32 MATERIALIZED lengthUTF8(input)"
    )
    local.execute("""CREATE TABLE end_user_id_remap (
        old_id UUID, new_id UUID, version DateTime64(6, 'UTC')
    ) ENGINE=ReplacingMergeTree(version) ORDER BY old_id""")
    record_property("clickhouse_version", local.version)
    try:
        yield local
    finally:
        local.session.close()
