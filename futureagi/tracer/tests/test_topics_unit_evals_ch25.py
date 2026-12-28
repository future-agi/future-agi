"""The evals kept on a Topics unit, read on a real ClickHouse: each result by
its newest stored version, so a result scored again gives its new value and a
deleted one gives none, with every version still stored."""

from __future__ import annotations

import uuid
from datetime import UTC, timedelta
from types import SimpleNamespace

import pytest

from conftest import _ch_test_native_client, _ch_test_owned_database
from tracer.services.clickhouse.v2 import query_service
from tracer.services.topics import unit_data
from tracer.tests.test_why_events_ch25 import H0
from tracer.tests.test_why_series_ch25 import CONFIG, EVAL_DDL, OTHER_CONFIG

pytestmark = pytest.mark.integration

START = H0.replace(tzinfo=UTC)
WINDOW = (START, START + timedelta(hours=2))
AGAIN, REMOVED, DROPPED, FAILED, TWICE, LATE = (
    str(uuid.UUID(int=0xF0 + i)) for i in range(6)
)
TRACES = [AGAIN, REMOVED, DROPPED, FAILED, TWICE, LATE]


def row(n, trace, passed, version=1, *, minutes=0, config=CONFIG, **state):
    return (
        uuid.UUID(int=n),
        uuid.UUID(trace),
        config,
        passed,
        float(passed),
        state.get("error", 0),
        state.get("deleted", 0),
        state.get("mirror_deleted", 0),
        H0 + timedelta(minutes=minutes),
        version,
    )


# Each list is its own insert, so both versions of a row stay stored.
FIRST = [
    row(1, AGAIN, 1),
    row(2, REMOVED, 1),
    row(3, DROPPED, 1),
    row(4, FAILED, 1),
    row(5, TWICE, 1),
    row(6, TWICE, 0, minutes=5),
    row(7, LATE, 1, minutes=120),
    row(8, AGAIN, 1, config=OTHER_CONFIG),
]
THEN = [
    row(1, AGAIN, 0, 2),
    row(2, REMOVED, 1, 2, deleted=1),
    row(3, DROPPED, 1, 2, mirror_deleted=1),
    row(4, FAILED, 1, 2, error=1),
]


@pytest.fixture
def evals(monkeypatch, settings):
    settings.CH25_EVAL_LOGGER_TABLE = "tracer_eval_logger"
    with (
        _ch_test_owned_database("test_topics_unit_evals_") as database,
        _ch_test_native_client(database=database) as client,
    ):
        client.execute(EVAL_DDL)
        for rows in (FIRST, THEN):
            client.execute(
                "INSERT INTO tracer_eval_logger (id, trace_id,"
                " custom_eval_config_id, output_bool, output_float, error, deleted,"
                " _peerdb_is_deleted, created_at, _peerdb_version) VALUES",
                rows,
            )

        class Service:
            def execute_ch_query(self, sql, params, **_options):
                found, columns = client.execute(sql, params, with_column_types=True)
                names = [name for name, _ in columns]
                return SimpleNamespace(
                    data=[dict(zip(names, values, strict=True)) for values in found]
                )

        monkeypatch.setattr(query_service, "V2AnalyticsQueryService", Service)
        yield


def test_a_unit_keeps_the_newest_version_of_each_live_result(evals):
    rows = unit_data._eval_rows(TRACES, [str(CONFIG)], WINDOW, unit_data._deadline())
    read = {(r["trace_id"], r["config_id"]): (r["passed"], r["score"]) for r in rows}
    assert read == {
        # Scored again: the new value, not the one it replaced.
        (AGAIN, str(CONFIG)): (0, 0.0),
        # Two results of one eval: the later one.
        (TWICE, str(CONFIG)): (0, 0.0),
        # Removed, dropped by the mirror, or failed when run again: none, and
        # a result written after the window is not read.
    }
