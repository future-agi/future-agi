"""The re-score sample statements run on a real ClickHouse: of a score eval's
rows, only the completed ones with a finite score are sampled; errored and
pending rows are left out, as the Why series leaves them out."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta

import pytest

from conftest import _ch_test_native_client, _ch_test_owned_database
from tracer.services.clickhouse.query_builders.eval_metrics import SCORE
from tracer.services.clickhouse.v2.query_builders import why_events

pytestmark = pytest.mark.integration

H0 = datetime(2026, 11, 30, 10)
CONFIG = uuid.UUID("00000000-0000-4000-8000-0000000000c3")
COMPLETED = uuid.UUID("00000000-0000-4000-8000-0000000000d1")
ERRORED = uuid.UUID("00000000-0000-4000-8000-0000000000d2")
PENDING = uuid.UUID("00000000-0000-4000-8000-0000000000d3")

# The columns the re-score statements read, with the legacy table's engine.
EVAL_DDL = """
CREATE TABLE tracer_eval_logger (
    id UUID,
    trace_id Nullable(UUID),
    custom_eval_config_id UUID,
    target_type String,
    output_float Nullable(Float64),
    output_str Nullable(String),
    error UInt8 DEFAULT 0,
    status LowCardinality(String) DEFAULT 'completed',
    deleted UInt8 DEFAULT 0,
    created_at DateTime64(6, 'UTC'),
    _peerdb_is_deleted UInt8 DEFAULT 0,
    _peerdb_version Int64
) ENGINE = ReplacingMergeTree(_peerdb_version)
ORDER BY (custom_eval_config_id, id)
"""

ROWS = [
    # id, trace, config, target type, score, error, status, created, version
    (uuid.UUID(int=1), COMPLETED, CONFIG, "trace", 0.5, 0, "completed", H0, 1),
    (uuid.UUID(int=2), ERRORED, CONFIG, "trace", 0.9, 1, "completed", H0, 1),
    (uuid.UUID(int=3), PENDING, CONFIG, "trace", 0.9, 0, "pending", H0, 1),
    # Target types only an errored and a pending row carry.
    (uuid.UUID(int=4), ERRORED, CONFIG, "span", 0.9, 1, "completed", H0, 1),
    (uuid.UUID(int=5), PENDING, CONFIG, "session", 0.9, 0, "pending", H0, 1),
]
WINDOW = (H0 - timedelta(hours=1), H0 + timedelta(hours=1))


@pytest.fixture(scope="module")
def ch():
    with _ch_test_owned_database("test_why_rescore_") as database:
        with _ch_test_native_client(database=database) as client:
            client.execute(EVAL_DDL)
            client.execute(
                "INSERT INTO tracer_eval_logger (id, trace_id,"
                " custom_eval_config_id, target_type, output_float, error,"
                " status, created_at, _peerdb_version) VALUES",
                ROWS,
            )
            yield client


def test_rescore_reads_only_completed_score_rows(ch, settings):
    settings.CH25_EVAL_LOGGER_TABLE = "tracer_eval_logger"
    # Counting the errored or pending rows would add their target types, and
    # their traces to the sample.
    sql, params = why_events.rescore_targets_query(str(CONFIG), *WINDOW, SCORE)
    assert ch.execute(sql, params) == [("trace",)]
    sql, params = why_events.rescore_sample_query(
        str(CONFIG), "traces", *WINDOW, 10, SCORE
    )
    assert ch.execute(sql, params) == [(str(COMPLETED),)]
