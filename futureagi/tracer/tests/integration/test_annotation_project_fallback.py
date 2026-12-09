"""Runtime contracts for the optional score project stamp, without table DDL."""

import pytest

from tracer.services.clickhouse.query_builders.expressions import (
    nullable_score_project_expr,
)
from tracer.services.clickhouse.query_builders.span_list import SpanListQueryBuilder

pytestmark = [pytest.mark.integration, pytest.mark.slow]

PROJECT = "11111111-1111-4111-8111-111111111111"
OTHER = "22222222-2222-4222-8222-222222222222"
LABEL = "44444444-4444-4444-4444-444444444444"


@pytest.fixture(params=["UUID", "Nullable(UUID)"])
def score_source(request):
    rows = [
        f"(1, '{PROJECT}')",
        f"(2, '{OTHER}')",
        "(3, '00000000-0000-0000-0000-000000000000')",
    ]
    if request.param == "Nullable(UUID)":
        rows.append("(4, NULL)")
    return (
        f"VALUES('id UInt64, tracer_project_id {request.param}', {', '.join(rows)})",
        [1, 3, 4] if request.param == "Nullable(UUID)" else [1, 3],
    )


def test_unstamped_scores_allow_dashboard_subject_match(ch_client, score_source):
    source, expected_ids = score_source
    stamp = nullable_score_project_expr("tracer_project_id")
    result = ch_client.query(f"""
        SELECT id FROM (SELECT id, {stamp} AS project FROM {source})
        WHERE project IS NULL OR project = toUUID('{PROJECT}')
        ORDER BY id
    """)
    assert [score_id for (score_id,) in result.result_rows] == expected_ids


def test_span_page_groups_unstamped_copies_together(ch_client, score_source):
    source, _ = score_source
    builder = SpanListQueryBuilder(project_id=PROJECT, annotation_label_ids=[LABEL])
    builder.ANNOTATION_TABLE = f"""(
        SELECT id, tracer_project_id, 'span' AS observation_span_id,
               toUUID('{LABEL}') AS label_id, 'value' AS value,
               1 AS _peerdb_version, 0 AS _peerdb_is_deleted, false AS deleted
        FROM {source}
    )"""
    query, params = builder.build_annotation_query(["span"], by_project=True)
    rows = ch_client._client.execute(query, params)
    assert len(rows) == 3
    assert {row[0] for row in rows} == {PROJECT, OTHER, None}
