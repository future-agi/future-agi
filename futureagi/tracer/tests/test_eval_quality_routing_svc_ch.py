"""ClickHouse integration checks for the svc eval readers' not-assessed
routing: the trace-score and child-span readers execute on a real ClickHouse,
and a late span's eval is left out of every score and counted as not assessed.

Needs a real ClickHouse (isolated owned database, same harness as
test_eval_quality_routing_exact_ch.py); skipped/NOT RUN without one.
"""

import json
from contextlib import contextmanager
from datetime import datetime, timedelta
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest

from conftest import (
    _ch_test_apply_v2_schema,
    _ch_test_native_client,
    _ch_test_owned_database,
    _open_ch_test_http_client,
)
from tracer.services.clickhouse.query_service import AnalyticsQueryService
from tracer.services.clickhouse.schema import CDC_EVAL_LOGGER, _to_single_node_engine
from tracer.tests._ch_seed import seed_ch_span

pytestmark = pytest.mark.integration

KEY = "fi.trial.after_deadline"
START = datetime.utcnow().replace(minute=0, second=0, microsecond=0) - timedelta(
    hours=1
)
PROJECT = "00000000-0000-4000-8000-000000000001"
ORGANIZATION = UUID(int=110803)


@contextmanager
def _store():
    with _ch_test_owned_database("test_add110_svc_") as database:
        _ch_test_apply_v2_schema(database)
        with _ch_test_native_client(database=database) as native:
            native.execute(_to_single_node_engine(CDC_EVAL_LOGGER))
            # Spans are seeded over HTTP into this same owned database; without
            # an explicit client seed_ch_span writes to the configured default.
            http = _open_ch_test_http_client(database=database)
            try:
                yield native, http
            finally:
                http.close()


@pytest.fixture(scope="module")
def store():
    with _store() as clients:
        yield clients


@pytest.fixture(autouse=True)
def _legacy_eval_table(settings):
    settings.CH25_EVAL_LOGGER_TABLE = "tracer_eval_logger"


@pytest.fixture
def svc(store):
    native, _http = store

    def execute_ch_query(query, params=None, **_kwargs):
        rows, columns = native.execute(query, params or {}, with_column_types=True)
        names = [name for name, _type in columns]
        return SimpleNamespace(
            data=[dict(zip(names, row, strict=True)) for row in rows]
        )

    service = AnalyticsQueryService()
    service.execute_ch_query = execute_ch_query
    return service


class _World:
    def __init__(self, native, http):
        self.native, self.http = native, http
        self.config = uuid4()
        self.trace = uuid4()
        self.fine, self.late = uuid4().hex[:16], uuid4().hex[:16]
        self.span(self.fine, late=False)
        self.span(self.late, late=True)

    def span(self, sid, *, late):
        seed_ch_span(
            {
                "id": sid,
                "project_id": PROJECT,
                "org_id": str(ORGANIZATION),
                "trace_id": str(self.trace),
                "trace_session_id": str(uuid4()),
                "end_user_id": str(uuid4()),
                "parent_span_id": None,
                "name": "svc",
                "observation_type": "llm",
                "status": "OK",
                "start_time": START + timedelta(minutes=5),
                "end_time": START + timedelta(minutes=6),
                "created_at": START,
                "updated_at": START,
                "span_attributes": {KEY: True} if late else {},
                "eval_attributes": {},
                "resource_attributes": {},
                "metadata": {},
                "input": "",
                "output": json.dumps({}),
                "span_events": [],
            },
            client=self.http,
        )

    def evaluation(self, sid, score):
        columns = {
            "id": uuid4(),
            "trace_id": self.trace,
            "trace_session_id": None,
            "observation_span_id": sid,
            "target_type": "span",
            "custom_eval_config_id": self.config,
            "output_float": score,
            "output_bool": int(score >= 0.5),
            "output_str_list": "[]",
            "status": "completed",
            "skipped_reason": None,
            "created_at": START + timedelta(minutes=10),
            "updated_at": START + timedelta(minutes=10),
            "_peerdb_synced_at": START,
            "_peerdb_version": 1,
            "_peerdb_is_deleted": 0,
            "deleted": 0,
        }
        names = list(columns)
        self.native.execute(
            f"INSERT INTO tracer_eval_logger ({', '.join(names)}) VALUES",
            [tuple(columns[n] for n in names)],
        )


def test_trace_scores_query_executes_with_not_assessed_count(svc):
    rows = svc.get_trace_eval_scores_ch(
        ["00000000-0000-4000-8000-0000000000aa"],
        ["00000000-0000-4000-8000-0000000000bb"],
        project_id=PROJECT,
    )
    assert rows == []


def test_children_query_executes(svc):
    assert svc.get_children_eval_metrics_ch(["nope"], project_id=PROJECT) == []


def test_late_span_eval_is_not_assessed(svc, store):
    """A late span's eval (a zero) is left out of the trace score and the
    child rows, and counted once as not assessed."""
    world = _World(*store)
    world.evaluation(world.fine, 0.8)
    world.evaluation(world.late, 0.0)

    scores = svc.get_trace_eval_scores_ch(
        [str(world.trace)], [str(world.config)], project_id=PROJECT
    )
    assert len(scores) == 1
    row = scores[0]
    assert row["float_count"] == 1
    assert row["float_score"] == pytest.approx(80.0)
    assert row["bool_count"] == 1
    assert row["bool_score"] == pytest.approx(100.0)
    assert row["not_assessed_count"] == 1

    children = svc.get_children_eval_metrics_ch(
        [world.fine, world.late], project_id=PROJECT
    )
    assert [child["span_id"] for child in children] == [world.fine]
