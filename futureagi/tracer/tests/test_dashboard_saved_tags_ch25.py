"""ClickHouse 25.3 execution tests for dashboard saved_tags grouping and filtering."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest

from tracer.services.clickhouse.v2 import saved_tags_writer
from tracer.services.clickhouse.v2.query_builders.dashboard import (
    DashboardQueryBuilderV2,
)
from tracer.services.clickhouse.v2.saved_tags_guard import clear_saved_tags_table_cache
from tracer.services.clickhouse.v2.saved_tags_writer import (
    ENTITY_SPAN,
    ENTITY_TRACE,
    write_saved_tags,
)
from tracer.tests._ch_seed import seed_ch_spans

pytestmark = pytest.mark.django_db

START = datetime(2026, 11, 1, 12, tzinfo=UTC)
ORGANIZATION_ID = str(uuid4())


@pytest.fixture(autouse=True)
def _saved_tags_on(settings):
    settings.FI_SAVED_TAGS_ENABLED = True
    clear_saved_tags_table_cache()
    yield
    clear_saved_tags_table_cache()


@pytest.fixture(scope="module")
def ch():
    from conftest import (
        _ch_test_apply_v2_schema,
        _ch_test_owned_database,
        _open_ch_test_http_client,
        _open_ch_test_native_client,
    )

    with _ch_test_owned_database("test_dashboard_saved_tags_") as database:
        _ch_test_apply_v2_schema(database)
        http = _open_ch_test_http_client(database=database)
        native = _open_ch_test_native_client(database=database, owned_database=database)
        try:
            yield SimpleNamespace(http=http, native=native)
        finally:
            http.close()
            native.disconnect()


@pytest.fixture
def saved_ch(ch, monkeypatch):
    monkeypatch.setattr(saved_tags_writer, "_get_client", lambda: ch.http)
    monkeypatch.setattr(saved_tags_writer, "_reset_client", lambda: None)
    return ch


def test_dashboard_raw_and_filtered_tag_queries_execute_on_ch25(saved_ch):
    project_id = str(uuid4())
    span_replaced = uuid4().hex[:16]
    span_cleared = uuid4().hex[:16]
    span_trace_tagged = uuid4().hex[:16]
    trace_a = str(uuid4())
    trace_b = str(uuid4())
    trace_c = str(uuid4())

    seed_ch_spans(
        [
            {
                "project_id": project_id,
                "trace_id": trace_a,
                "id": span_replaced,
                "parent_span_id": "",
                "name": "span-a",
                "status": "OK",
                "observation_type": "llm",
                "service_name": "svc",
                "start_time": START,
                "end_time": START + timedelta(milliseconds=50),
                "created_at": START,
                "updated_at": START,
                "tags": ["ingested-old"],
            },
            {
                "project_id": project_id,
                "trace_id": trace_b,
                "id": span_cleared,
                "parent_span_id": "",
                "name": "span-b",
                "status": "OK",
                "observation_type": "llm",
                "service_name": "svc",
                "start_time": START,
                "end_time": START + timedelta(milliseconds=50),
                "created_at": START,
                "updated_at": START,
                "tags": ["ingested-cleared"],
            },
            {
                "project_id": project_id,
                "trace_id": trace_c,
                "id": span_trace_tagged,
                "parent_span_id": "",
                "name": "span-c",
                "status": "OK",
                "observation_type": "llm",
                "service_name": "svc",
                "start_time": START,
                "end_time": START + timedelta(milliseconds=50),
                "created_at": START,
                "updated_at": START,
                "tags": [],
            },
        ],
        client=saved_ch.http,
        version_from_created_at=True,
    )

    write_saved_tags(
        project_id=project_id,
        entity_type=ENTITY_SPAN,
        entity_id=span_replaced,
        tags=[{"name": "saved-span", "color": "#22c55e"}],
        organization_id=ORGANIZATION_ID,
    )
    write_saved_tags(
        project_id=project_id,
        entity_type=ENTITY_SPAN,
        entity_id=span_cleared,
        tags=[],
        organization_id=ORGANIZATION_ID,
    )
    write_saved_tags(
        project_id=project_id,
        entity_type=ENTITY_TRACE,
        entity_id=trace_c,
        tags=["saved-trace"],
        organization_id=ORGANIZATION_ID,
    )

    base_config = {
        "workflow": "observability",
        "project_ids": [project_id],
        "organization_id": ORGANIZATION_ID,
        "workspace_id": str(uuid4()),
        "time_range": {
            "custom_start": (START - timedelta(hours=1)).isoformat(),
            "custom_end": (START + timedelta(hours=1)).isoformat(),
        },
        "granularity": "day",
        "metrics": [
            {
                "name": "span_count",
                "type": "system_metric",
                "aggregation": "count",
            }
        ],
    }

    bd_sql, bd_params, _ = DashboardQueryBuilderV2(
        {
            **base_config,
            "breakdowns": [{"type": "system_metric", "name": "tag"}],
            "filters": [],
        }
    ).build_all_queries()[0]
    bd_rows = saved_ch.native.execute(bd_sql, bd_params)
    counts_by_tag = {row[1]: row[2] for row in bd_rows}
    assert counts_by_tag == {"saved-span": 1, "saved-trace": 1}

    flt_sql, flt_params, _ = DashboardQueryBuilderV2(
        {
            **base_config,
            "breakdowns": [],
            "filters": [
                {
                    "source": "traces",
                    "metric_type": "system_metric",
                    "metric_name": "tag",
                    "operator": "equal_to",
                    "value": "saved-span",
                }
            ],
        }
    ).build_all_queries()[0]
    flt_rows = saved_ch.native.execute(flt_sql, flt_params)
    assert len(flt_rows) == 1
    assert flt_rows[0][1] == 1
