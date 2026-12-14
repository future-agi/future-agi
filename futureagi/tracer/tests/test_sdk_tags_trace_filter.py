"""Regression tests for OME-1541: SDK ``tag.tags`` propagation and Observe Tag filter.

Verifies that:
1. SDK ``tag.tags`` collected on spans propagate onto Trace.tags during Django
   ingestion (without clobbering existing trace tags) and serialize cleanly into
   ClickHouse ``traces.tags`` via ``trace_writer._trace_to_row``.
2. The ClickHouse v2 Observe trace-list Tag filter (``ClickHouseFilterBuilderV2``)
   uses the indexed/project-scoped ``traces`` dimension (100M+ scale-safe, no
   unindexed full-table span JSON scans) and returns traces tagged via SDK
   ``tag.tags`` when executed against ClickHouse (chdb).
"""

from __future__ import annotations

import json
import uuid
from collections import defaultdict
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from tracer.services.clickhouse.v2.query_builders.filters import (
    ClickHouseFilterBuilderV2,
)
from tracer.services.clickhouse.v2.trace_writer import _TRACE_COLUMNS, _trace_to_row
from tracer.utils.trace_ingestion import (
    _merge_trace_tags,
    _normalize_trace_tags,
    _prepare_trace_update_data,
)


def test_normalize_and_merge_sdk_tags():
    assert _normalize_trace_tags('["prod", "canary", "prod", ""]') == ["prod", "canary"]
    assert _normalize_trace_tags(["alpha", "beta", "alpha"]) == ["alpha", "beta"]
    assert _normalize_trace_tags("smoke-tag") == ["smoke-tag"]
    assert _normalize_trace_tags('{"not": "list"}') == []
    assert _normalize_trace_tags(None) == []
    assert _merge_trace_tags(["manual-tag"], ["prod", "manual-tag", "canary"]) == [
        "manual-tag",
        "prod",
        "canary",
    ]


def test_prepare_trace_update_data_propagates_sdk_tags_from_root_and_child_spans():
    trace_id = str(uuid.uuid4())
    project = SimpleNamespace(id=uuid.uuid4())
    traces_to_update: dict[str, dict] = defaultdict(dict)

    _prepare_trace_update_data(
        traces_to_update,
        {"trace": trace_id, "project": project},
        {"parent_span_id": None, "input": "hi", "tags": ["prod", "canary"]},
        {},
    )
    _prepare_trace_update_data(
        traces_to_update,
        {"trace": trace_id, "project": project},
        {"parent_span_id": "root-span", "tags": ["canary", "team:core"]},
        {},
    )

    assert traces_to_update[trace_id]["tags"] == ["prod", "canary", "team:core"]


def test_trace_writer_serializes_sdk_tags_for_clickhouse_traces_table():
    now = datetime(2026, 12, 14, 1, 2, 3, tzinfo=UTC)
    trace = SimpleNamespace(
        id=uuid.uuid4(),
        project_id=uuid.uuid4(),
        project_version_id=None,
        name="sdk-tagged-root",
        session_id=None,
        external_id=None,
        tags=["prod", "canary"],
        metadata={},
        input="hello",
        output="world",
        error="",
        error_analysis_status="PENDING",
        created_at=now,
        updated_at=now,
        deleted=False,
    )
    row = dict(zip(_TRACE_COLUMNS, _trace_to_row(trace), strict=True))
    assert json.loads(row["tags"]) == ["prod", "canary"]


def test_observe_trace_list_tag_filter_matches_sdk_tagged_traces_in_clickhouse():
    chdb = pytest.importorskip("chdb")

    project_id = str(uuid.uuid4())
    tagged_trace_id = str(uuid.uuid4())
    untagged_trace_id = str(uuid.uuid4())
    other_tag_trace_id = str(uuid.uuid4())

    session = chdb.session.Session()
    try:
        session.query("CREATE DATABASE IF NOT EXISTS test_ome1541")
        session.query(
            """
            CREATE TABLE test_ome1541.traces (
                id UUID,
                project_id UUID,
                tags String DEFAULT '[]',
                is_deleted UInt8 DEFAULT 0,
                _version UInt64
            ) ENGINE = ReplacingMergeTree(_version, is_deleted)
            ORDER BY (project_id, id)
            """
        )
        session.query(
            """
            CREATE TABLE test_ome1541.spans (
                id String,
                trace_id String,
                project_id UUID,
                tags String DEFAULT '[]'
            ) ENGINE = MergeTree
            ORDER BY (project_id, trace_id, id)
            """
        )
        session.query(
            f"""
            INSERT INTO test_ome1541.traces (id, project_id, tags, is_deleted, _version) VALUES
                ('{tagged_trace_id}', '{project_id}', '["prod","canary"]', 0, 100),
                ('{untagged_trace_id}', '{project_id}', '[]', 0, 100),
                ('{other_tag_trace_id}', '{project_id}', '["staging"]', 0, 100)
            """
        )
        session.query(
            f"""
            INSERT INTO test_ome1541.spans (id, trace_id, project_id, tags) VALUES
                ('s1', '{tagged_trace_id}', '{project_id}', '["prod","canary"]'),
                ('s2', '{untagged_trace_id}', '{project_id}', '[]'),
                ('s3', '{other_tag_trace_id}', '{project_id}', '["staging"]')
            """
        )

        builder = ClickHouseFilterBuilderV2(
            project_id=project_id, candidate_ids_param="candidate_trace_ids"
        )
        where_sql, params = builder.translate(
            [
                {
                    "column_id": "tags",
                    "filter_config": {
                        "col_type": "SYSTEM_METRIC",
                        "filter_type": "array",
                        "filter_op": "contains",
                        "filter_value": ["prod"],
                    },
                }
            ]
        )

        # Scale gate (#4178): filter must query the indexed `traces` dimension
        # scoped by project_id + candidate_trace_ids, never full-table span JSON scans.
        assert "FROM traces" in where_sql
        assert "%(project_id)s" in where_sql
        assert "%(candidate_trace_ids)s" in where_sql
        assert "span_attributes_raw" not in where_sql
        assert " FINAL" not in where_sql

        def _sql_literal(v):
            if isinstance(v, (list, tuple)):
                return "(" + ", ".join(_sql_literal(x) for x in v) + ")"
            if isinstance(v, str):
                return "'" + v.replace("'", "''") + "'"
            return str(v)

        all_params = {
            **params,
            "project_id": project_id,
            "candidate_trace_ids": [
                tagged_trace_id,
                untagged_trace_id,
                other_tag_trace_id,
            ],
        }
        rendered_where = where_sql.replace("FROM traces", "FROM test_ome1541.traces")
        for key, val in all_params.items():
            rendered_where = rendered_where.replace(f"%({key})s", _sql_literal(val))

        result = session.query(
            f"""
            SELECT trace_id
            FROM test_ome1541.spans
            WHERE project_id = toUUID('{project_id}')
              AND ({rendered_where})
            """,
            "JSONCompact",
        )
        matched_ids = [row[0] for row in json.loads(result.bytes())["data"]]
        assert matched_ids == [tagged_trace_id]
    finally:
        session.cleanup()
