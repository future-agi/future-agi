"""ADD110 routing (group dash) ClickHouse integration: a late span's eval is
not assessed, so it never satisfies an eval-value filter or has_eval.

Needs a real ClickHouse (isolated owned database, same harness as
test_add110_late_span_c5_eval_metrics.py); skipped/NOT RUN without one.
"""

import json
from contextlib import contextmanager
from datetime import datetime, timedelta
from uuid import UUID, uuid4

import pytest

from conftest import (
    _ch_test_apply_v2_schema,
    _ch_test_native_client,
    _ch_test_owned_database,
    _open_ch_test_http_client,
)
from tracer.services.clickhouse.query_builders.filters import (
    ClickHouseFilterBuilder,
    EvalFilterMetadata,
)
from tracer.services.clickhouse.schema import CDC_EVAL_LOGGER, _to_single_node_engine
from tracer.tests._ch_seed import seed_ch_span

KEY = "fi.trial.after_deadline"
START = datetime.utcnow().replace(minute=0, second=0, microsecond=0) - timedelta(
    hours=1
)
PROJECT = UUID(int=110601)
ORGANIZATION = UUID(int=110603)

pytestmark = pytest.mark.integration


@contextmanager
def _store():
    with _ch_test_owned_database("test_add110_dash_") as database:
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


class _World:
    def __init__(self, native, http):
        self.native, self.http = native, http
        self.config = uuid4()
        self.trace = uuid4()
        self.late, self.fine = uuid4().hex[:16], uuid4().hex[:16]

    def span(self, sid, late):
        attributes = {KEY: True} if late else {}
        seed_ch_span(
            {
                "id": sid,
                "project_id": str(PROJECT),
                "org_id": str(ORGANIZATION),
                "trace_id": str(self.trace),
                "trace_session_id": str(uuid4()),
                "end_user_id": str(uuid4()),
                "parent_span_id": None,
                "name": "dash",
                "observation_type": "llm",
                "status": "OK",
                "start_time": START + timedelta(minutes=5),
                "end_time": START + timedelta(minutes=6),
                "created_at": START,
                "updated_at": START,
                "span_attributes": attributes,
                "eval_attributes": {},
                "resource_attributes": {},
                "metadata": {},
                "input": "",
                "output": json.dumps({}),
                "span_events": [],
            },
            client=self.http,
        )

    def evaluation(self, sid, score, *, status="completed", skipped_reason=None):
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
            "status": status,
            "skipped_reason": skipped_reason,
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

    def spans_matching(self, where, params):
        rows = self.native.execute(
            "SELECT id FROM spans FINAL WHERE project_id = %(project_id)s "
            f"AND trace_id = %(trace)s AND is_deleted = 0 AND {where}",
            {
                **params,
                "project_id": str(PROJECT),
                "trace": str(self.trace),
                # A builder with score_date_scope (the default, as the monitor
                # metrics reader uses it) bounds its eval scan by the outer
                # query's start_date, so the caller binds it.
                "start_date": START,
            },
        )
        return {row[0] for row in rows}

    def eval_filter(self, op, value, **kwargs):
        eval_id = str(self.config)
        builder = ClickHouseFilterBuilder(
            project_id=str(PROJECT),
            query_mode=ClickHouseFilterBuilder.QUERY_MODE_SPAN,
            eval_filter_metadata={
                eval_id: EvalFilterMetadata((str(self.config),), "SCORE")
            },
            **kwargs,
        )
        return builder.translate(
            [
                {
                    "column_id": eval_id,
                    "filter_config": {
                        "col_type": ClickHouseFilterBuilder.EVAL_METRIC,
                        "filter_op": op,
                        "filter_value": value,
                    },
                }
            ]
        )


def _world(store):
    world = _World(*store)
    world.span(world.late, True)
    world.span(world.fine, False)
    return world


def test_late_span_eval_does_not_satisfy_value_filter(store):
    world = _world(store)
    world.evaluation(world.late, 0.9)
    world.evaluation(world.fine, 0.9)
    where, params = world.eval_filter("greater_than", 50)
    assert world.spans_matching(where, params) == {world.fine}


def test_late_span_eval_is_not_a_zero_in_range_filter(store):
    world = _world(store)
    world.evaluation(world.late, 0.0)
    world.evaluation(world.fine, 0.0)
    where, params = world.eval_filter("between", [0, 10])
    assert world.spans_matching(where, params) == {world.fine}


def test_late_input_skip_row_does_not_satisfy_value_filter(store):
    world = _world(store)
    world.evaluation(world.fine, 0.9, status="skipped", skipped_reason=KEY)
    where, params = world.eval_filter("greater_than", 50)
    assert world.spans_matching(where, params) == set()


def test_has_eval_ignores_late_span_eval(store):
    world = _world(store)
    world.evaluation(world.late, 0.9)
    builder = ClickHouseFilterBuilder(
        project_id=str(PROJECT), query_mode=ClickHouseFilterBuilder.QUERY_MODE_SPAN
    )
    where, params = builder.translate(
        [
            {
                "column_id": "has_eval",
                "filter_config": {
                    "filter_type": "boolean",
                    "filter_op": "equals",
                    "filter_value": True,
                },
            }
        ]
    )
    assert world.spans_matching(where, params) == set()
    world.evaluation(world.fine, 0.9)
    assert world.spans_matching(where, params) == {world.fine}
