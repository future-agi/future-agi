"""ClickHouse integration: exact_graph_reads / graph_dispatch eval readers treat
a late-span eval (fi.trial.after_deadline) as NOT ASSESSED.

Needs a real ClickHouse (same owned-database harness as
test_add110_late_span_c5_eval_metrics.py); not runnable without one.
"""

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
from tracer.services.clickhouse import exact_graph_reads as egr
from tracer.services.clickhouse import graph_dispatch as gd
from tracer.services.clickhouse.bounded_graph_reads import GraphCandidateSample
from tracer.services.clickhouse.schema import CDC_EVAL_LOGGER, _to_single_node_engine
from tracer.tests._ch_seed import seed_ch_span

KEY = "fi.trial.after_deadline"
START = datetime.utcnow().replace(minute=0, second=0, microsecond=0) - timedelta(
    hours=1
)
END = START + timedelta(hours=2)
PROJECT = UUID(int=110701)
OTHER_PROJECT = UUID(int=110702)
ORGANIZATION = UUID(int=110703)


@contextmanager
def _store():
    with _ch_test_owned_database("test_add110_exact_routing_") as database:
        _ch_test_apply_v2_schema(database)
        with _ch_test_native_client(database=database) as native:
            native.execute(_to_single_node_engine(CDC_EVAL_LOGGER))
            http = _open_ch_test_http_client(database=database)
            try:
                yield native, http
            finally:
                http.close()


@pytest.fixture
def store(settings):
    settings.CH25_EVAL_LOGGER_TABLE = "tracer_eval_logger"
    with _store() as value:
        yield value


class _Analytics:
    def __init__(self, native):
        self.native = native

    def execute_ch_query(self, query, params, **_kwargs):
        rows, columns = self.native.execute(query, params, with_column_types=True)
        names = [name for name, _type in columns]
        return SimpleNamespace(
            data=[dict(zip(names, row, strict=True)) for row in rows]
        )


class World:
    def __init__(self, native, http):
        self.native, self.http = native, http
        self.config = uuid4()
        self.trace = uuid4()
        self.timely, self.late = uuid4().hex[:16], uuid4().hex[:16]
        self.root = uuid4().hex[:16]
        for sid, late in ((self.timely, False), (self.late, True)):
            self.span(sid, late)

    def span(self, sid, late, project=PROJECT):
        attributes = {KEY: True} if late else {}
        seed_ch_span(
            {
                "id": sid,
                "project_id": str(project),
                "org_id": str(ORGANIZATION),
                "trace_id": str(self.trace),
                "trace_session_id": str(uuid4()),
                "end_user_id": str(uuid4()),
                "parent_span_id": None,
                "name": "exact-routing",
                "observation_type": "llm",
                "status": "OK",
                "start_time": START + timedelta(minutes=5),
                "end_time": START + timedelta(minutes=6),
                "created_at": START + timedelta(seconds=1),
                "updated_at": START + timedelta(seconds=1),
                "span_attributes": attributes,
                "eval_attributes": {},
                "resource_attributes": {},
                "metadata": {},
                "input": "",
                "output": "",
                "span_events": [],
            },
            client=self.http,
        )

    def evaluation(self, sid, value, *, trace=None, status="completed", reason=None):
        row = {
            "id": uuid4(),
            "trace_id": trace or self.trace,
            "trace_session_id": uuid4(),
            "observation_span_id": sid,
            "target_type": "span",
            "custom_eval_config_id": self.config,
            "output_float": float(value),
            "output_bool": int(value),
            "output_str_list": "[]",
            "status": status,
            "skipped_reason": reason,
            "created_at": START + timedelta(minutes=10),
            "updated_at": START + timedelta(minutes=10),
            "_peerdb_synced_at": START,
            "_peerdb_version": 1,
            "_peerdb_is_deleted": 0,
            "deleted": 0,
        }
        columns = list(row)
        self.native.execute(
            f"INSERT INTO tracer_eval_logger ({', '.join(columns)}) VALUES",
            [tuple(row[c] for c in columns)],
        )


def _sample(world):
    rows = (
        {"trace_id": str(world.trace), "id": world.timely},
        {"trace_id": str(world.trace), "id": world.late},
    )
    return GraphCandidateSample(
        rows=rows,
        query_complete=True,
        query_status="complete",
        query_error_code=None,
        window_start=START,
        window_end=END,
        elapsed_ms=0.0,
        query_count=1,
        rows_returned=len(rows),
        result_payload_bytes=0,
        total_rows_lower_bound=len(rows),
    )


def test_graph_event_rows_flag_late_span_eval_not_assessed(store):
    world = World(*store)
    world.evaluation(world.timely, 1)
    world.evaluation(world.late, 0)
    rows, _truncated, _queries, _returned = gd._finite_eval_rows(
        analytics=_Analytics(world.native),
        sample=_sample(world),
        observe_type="span",
        eval_config_id=str(world.config),
        project_id=str(PROJECT),
        started=gd.monotonic(),
    )
    assert sorted(row["graph_not_assessed"] for row in rows) == [0, 1]
    values = gd._eval_bucket_values(rows, interval="hour", output_type="SCORE")
    assert [count for _score, count in values.values()] == [1]
    assert [score for score, _count in values.values()] == [100.0]


def test_graph_event_rows_late_skip_row_is_not_assessed(store):
    world = World(*store)
    world.evaluation(
        world.timely, 0, status="skipped", reason="fi.trial.after_deadline"
    )
    rows, *_ = gd._finite_eval_rows(
        analytics=_Analytics(world.native),
        sample=_sample(world),
        observe_type="span",
        eval_config_id=str(world.config),
        project_id=str(PROJECT),
        started=gd.monotonic(),
    )
    assert [row["graph_not_assessed"] for row in rows] == [1]


def test_graph_event_rows_other_project_span_is_not_late(store):
    """The span lookup is project scoped: a late marker in another project's
    span with the same ids must not mark this project's eval not assessed."""
    world = World(*store)
    world.evaluation(world.timely, 1)
    rows, *_ = gd._finite_eval_rows(
        analytics=_Analytics(world.native),
        sample=_sample(world),
        observe_type="span",
        eval_config_id=str(world.config),
        project_id=str(OTHER_PROJECT),
        started=gd.monotonic(),
    )
    assert [row["graph_not_assessed"] for row in rows] == [0]


def test_partition_candidates_drop_traces_with_only_late_evals(store):
    world = World(*store)
    world.evaluation(world.late, 1)
    sql, params = egr._eval_partition_trace_ids_sql()
    rows = world.native.execute(
        sql,
        {
            **params,
            "project_id": str(PROJECT),
            "eval_config_id": str(world.config),
            "start_date": START,
            "end_date": END,
        },
    )
    assert rows == []
    world.evaluation(world.timely, 1)
    rows = world.native.execute(
        sql,
        {
            **params,
            "project_id": str(PROJECT),
            "eval_config_id": str(world.config),
            "start_date": START,
            "end_date": END,
        },
    )
    assert rows == [(str(world.trace),)]
