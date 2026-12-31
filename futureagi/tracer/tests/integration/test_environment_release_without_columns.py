"""Environment and release on real ClickHouse before 028 has added their columns.

``spans`` is swapped for an empty copy without ``environment`` and ``release``,
as it is until 028_environment_release.sql is applied. Value lists, charts,
list filters and public metrics must answer from the spans' attributes, and
switch to the columns once they exist.
"""

import json
import uuid
from datetime import timedelta
from types import SimpleNamespace

import pytest

from tracer.services.clickhouse.filter_value_reads import (
    read_span_system_filter_values,
)
from tracer.services.clickhouse.v2 import env_release_columns
from tracer.services.clickhouse.v2.query_builders.dashboard import (
    DashboardQueryBuilderV2,
)
from tracer.services.clickhouse.v2.query_service import V2AnalyticsQueryService
from tracer.services.public_query.service import metrics_query
from tracer.tests._ch_seed import seed_ch_spans
from tracer.tests.integration._seed import _NOW
from tracer.tests.integration.test_environment_release_attributes import (
    _SESSION_LIST_URL,
    _SPAN_LIST_URL,
    _TRACE_LIST_URL,
    _env_release_filters,
    _minted_spans,
    _seed_traces,
    _total_rows,
    _values,
)

pytestmark = [pytest.mark.integration, pytest.mark.slow, pytest.mark.django_db]

_ENVIRONMENTS = ("res", "span", "pad", "renv")
_RELEASES = ("rel", "srel", "prel", "date")


@pytest.fixture
def spans_without_columns(ch_schema):
    """``spans`` without the two columns; the full table comes back afterwards."""
    full = f"spans_full_{uuid.uuid4().hex[:8]}"
    env_release_columns.clear_environment_release_columns_cache()
    ch_schema.command(f"RENAME TABLE spans TO {full}")
    try:
        ch_schema.command(f"CREATE TABLE spans AS {full}")
        for statement in (
            "DROP INDEX IF EXISTS idx_environment",
            "DROP INDEX IF EXISTS idx_release",
            "DROP COLUMN environment",
            "DROP COLUMN release",
        ):
            ch_schema.command(f"ALTER TABLE spans {statement}")
        yield ch_schema
    finally:
        ch_schema.command("DROP TABLE IF EXISTS spans SYNC")
        ch_schema.command(f"RENAME TABLE {full} TO spans")
        env_release_columns.clear_environment_release_columns_cache()


def _dashboard_series(project_id, **config):
    """``{series name: spans}`` of a span-count chart over the minted hour."""
    builder = DashboardQueryBuilderV2(
        {
            "project_ids": [str(project_id)],
            "granularity": "day",
            "time_range": {
                "custom_start": _NOW.isoformat(),
                "custom_end": (_NOW + timedelta(hours=1)).isoformat(),
            },
            "metrics": [
                {
                    "id": "span_count",
                    "name": "span_count",
                    "type": "system_metric",
                    "source": "traces",
                    "aggregation": "count",
                }
            ],
            "filters": [],
            "breakdowns": [],
            **config,
        }
    )
    service = V2AnalyticsQueryService()
    series = {}
    for sql, params, _info in builder.build_all_queries():
        for row in service.execute_ch_query(sql, params).data:
            name = str(row.get("breakdown_value", "total"))
            series[name] = series.get(name, 0) + int(row["value"])
    return series


def test_value_lists_answer_from_the_attributes(spans_without_columns, ch_routes_on):
    values = _values(uuid.uuid4().hex[:10])
    project_id = uuid.uuid4()
    seed_ch_spans(_minted_spans(project_id, values))

    read = {
        name: read_span_system_filter_values(
            V2AnalyticsQueryService(),
            project_ids=[str(project_id)],
            metric_name=name,
            now=_NOW + timedelta(hours=1),
        ).values
        for name in ("environment", "release")
    }

    assert set(read["environment"]) == {
        "default",
        *(values[name] for name in _ENVIRONMENTS),
    }
    assert set(read["release"]) == {values[name] for name in _RELEASES}


def test_charts_answer_from_the_attributes(spans_without_columns, ch_routes_on):
    values = _values(uuid.uuid4().hex[:10])
    project_id = uuid.uuid4()
    seed_ch_spans(_minted_spans(project_id, values))

    def by(name):
        return _dashboard_series(
            project_id,
            breakdowns=[{"name": name, "type": "system_metric", "source": "traces"}],
        )

    environments = by("environment")
    assert sum(environments.values()) == 5
    assert {values[name]: 1 for name in _ENVIRONMENTS}.items() <= environments.items()
    releases = by("release")
    assert sum(releases.values()) == 5
    assert {values[name]: 1 for name in _RELEASES}.items() <= releases.items()

    only = _dashboard_series(
        project_id,
        filters=[
            {
                "metric_type": "system_metric",
                "metric_name": "environment",
                "operator": "equal_to",
                "value": values["res"],
                "source": "traces",
            }
        ],
    )
    assert sum(only.values()) == 1


@pytest.mark.parametrize("url", [_SPAN_LIST_URL, _TRACE_LIST_URL, _SESSION_LIST_URL])
@pytest.mark.parametrize(
    ("column", "value_name"), [("environment", "res"), ("release", "prel")]
)
def test_lists_filter_by_the_attributes(
    spans_without_columns,
    auth_client,
    seeded_corpus,
    ch_routes_on,
    url,
    column,
    value_name,
):
    values = _values(uuid.uuid4().hex[:10])
    spans = _minted_spans(seeded_corpus.project.id, values)
    seed_ch_spans(spans)
    _seed_traces(spans_without_columns, spans)

    resp = auth_client.get(
        url,
        {
            "project_id": str(seeded_corpus.project.id),
            "page_number": 0,
            "page_size": 100,
            "filters": json.dumps(_env_release_filters(column, values[value_name])),
        },
    )

    assert resp.status_code == 200, getattr(resp, "content", resp)
    assert _total_rows(resp.data) == 1


def test_public_metrics_group_by_the_attributes(spans_without_columns, ch_routes_on):
    values = _values(uuid.uuid4().hex[:10])
    project = SimpleNamespace(id=uuid.uuid4())
    seed_ch_spans(_minted_spans(project.id, values))

    page = metrics_query(
        project,
        start_time=_NOW,
        end_time=_NOW + timedelta(hours=1),
        interval="none",
        group_by="environment",
        metrics=["span_count"],
        limit=10,
    )

    assert {series["group"] for series in page.data} == {
        "default",
        *(values[name] for name in _ENVIRONMENTS),
    }


def test_the_columns_are_read_once_they_exist(
    spans_without_columns, ch_routes_on, monkeypatch
):
    """028 can be applied while the app runs: nothing is restarted."""
    now = SimpleNamespace(value=1_000.0)
    monkeypatch.setattr(env_release_columns, "_monotonic", lambda: now.value)
    project_id = uuid.uuid4()
    seed_ch_spans(_minted_spans(project_id, _values(uuid.uuid4().hex[:10])))
    breakdowns = [{"name": "release", "type": "system_metric", "source": "traces"}]
    before = _dashboard_series(project_id, breakdowns=breakdowns)
    assert not env_release_columns.environment_release_columns_exist()

    spans_without_columns.command(
        "ALTER TABLE spans "
        "ADD COLUMN environment LowCardinality(String) DEFAULT 'default', "
        "ADD COLUMN release LowCardinality(String) DEFAULT ''"
    )
    now.value += env_release_columns.RECHECK_SECONDS

    assert env_release_columns.environment_release_columns_exist()
    assert _dashboard_series(project_id, breakdowns=breakdowns) == before
