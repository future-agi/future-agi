"""The arrival pager pages a DateTime64 arrival column exactly.

clickhouse-driver binds a ``datetime`` parameter in whole seconds. The pager
used to bind the last row's ``_peerdb_synced_at`` back as a ``datetime``, so
once at least a page of rows (200) shared one second, the next page repeated
the last one and the read never advanced. It now orders, pages and bounds a
DateTime64 arrival column by its integer epoch microseconds, and raises when a
page does not advance.

The live tests run the real pager on the ClickHouse sidecar against bursts
that share one microsecond and one second.
"""

from __future__ import annotations

import os
import uuid
from contextlib import ExitStack
from datetime import UTC, datetime, timedelta

import pytest

from conftest import _ch_test_native_client, _ch_test_owned_database
from tracer.selectors.eval_tasks import continuous_candidates as pager

PAGE = pager._RELATION_PAGE_SIZE
ARRIVAL = "toUnixTimestamp64Micro(_peerdb_synced_at)"


class _Result:
    def __init__(self, data):
        self.data = data


def _budget():
    return pager._ReadBudget(pager.time.monotonic() + 30)


def _read(analytics, *, floor, ceiling):
    return pager._read_relation_refs_paged(
        analytics,
        project_id=str(uuid.uuid4()),
        table="tracer_eval_logger",
        arrival_column="_peerdb_synced_at",
        arrival_predicate=pager._arrival_window_sql("_peerdb_synced_at"),
        bounds=pager._arrival_window_bounds(floor, ceiling),
        project_predicate="",
        budget=_budget(),
    )


def _row(arrival_us, relation_id, trace_id):
    return {
        "arrival_order": arrival_us,
        "relation_id": relation_id,
        "trace_id": trace_id,
        "span_id": "",
        "session_id": "",
    }


@pytest.mark.unit
def test_keyset_binds_integer_microseconds(monkeypatch):
    monkeypatch.setattr(
        pager, "_expand_relation_ref_page", lambda *_, refs, **__: list(refs)
    )
    arrival_us = 1_796_400_000_123_456
    ids = sorted(str(uuid.uuid4()) for _ in range(PAGE + 1))
    calls = []

    class Analytics:
        def execute_ch_query(self, query, params, *, timeout_ms, settings):
            calls.append((query, dict(params)))
            if len(calls) == 1:
                return _Result(
                    [_row(arrival_us, i, f"t{n}") for n, i in enumerate(ids[:PAGE])]
                )
            return _Result([_row(arrival_us, ids[PAGE], "last")])

    floor = datetime(2026, 12, 4, 1, 0, 0, 250_000, tzinfo=UTC)
    refs = _read(Analytics(), floor=floor, ceiling=floor + timedelta(seconds=1))

    assert len(refs) == PAGE + 1
    first, second = calls
    assert f"{ARRIVAL} AS arrival_order" in first[0]
    assert f"{ARRIVAL} >= %(arrival_floor_us)s" in first[0]
    assert first[1]["arrival_floor_us"] == 1_796_346_000_250_000
    assert f"{ARRIVAL} > %(relation_after_order)s" in second[0]
    assert second[1]["relation_after_order"] == arrival_us
    assert second[1]["relation_after_id"] == ids[PAGE - 1]


@pytest.mark.unit
def test_a_page_that_does_not_advance_fails_closed(monkeypatch):
    monkeypatch.setattr(
        pager, "_expand_relation_ref_page", lambda *_, refs, **__: list(refs)
    )
    page = [_row(7, f"id-{n:03d}", f"t{n}") for n in range(PAGE)]

    class Analytics:
        def execute_ch_query(self, query, params, *, timeout_ms, settings):
            return _Result(page)

    floor = datetime(2026, 12, 4, tzinfo=UTC)
    with pytest.raises(pager.ContinuousCandidateReadError, match="did not advance"):
        _read(Analytics(), floor=floor, ceiling=floor + timedelta(hours=1))


@pytest.mark.unit
def test_version_arrival_stays_integer_nanoseconds():
    assert pager._arrival_order_sql("_version") == "_version"
    assert pager._arrival_order_sql("_peerdb_synced_at") == ARRIVAL


class _LiveAnalytics:
    def __init__(self, client):
        self.client = client
        self.queries = 0

    def execute_ch_query(self, query, params, *, timeout_ms, settings):
        self.queries += 1
        rows, columns = self.client.execute(
            query, params, with_column_types=True, settings=settings
        )
        names = [name for name, _ in columns]
        return _Result([dict(zip(names, row, strict=True)) for row in rows])


@pytest.fixture
def ch():
    with ExitStack() as stack:
        try:
            database = stack.enter_context(_ch_test_owned_database("test_arrival_"))
            client = stack.enter_context(_ch_test_native_client(database=database))
        except pytest.skip.Exception as exc:
            # The CI job names its sidecar, so a skip there would hide the check.
            if os.environ.get("GITHUB_ACTIONS") == "true":
                pytest.fail(f"ClickHouse sidecar required in CI: {exc}")
            raise
        yield client


@pytest.mark.integration
@pytest.mark.parametrize("precision", [6, 9])
def test_live_bursts_in_one_second_are_read_once(ch, monkeypatch, precision):
    monkeypatch.setattr(
        pager, "_expand_relation_ref_page", lambda *_, refs, **__: list(refs)
    )
    ch.execute(
        "CREATE TABLE tracer_eval_logger (id UUID, trace_id Nullable(UUID), "
        "observation_span_id Nullable(String), trace_session_id Nullable(UUID), "
        f"_peerdb_synced_at DateTime64({precision})) "
        "ENGINE = MergeTree ORDER BY id"
    )
    second = datetime(2026, 12, 4, 5, 0, 0, tzinfo=UTC)
    same_micro = second + timedelta(microseconds=123_456)
    rows = [(uuid.uuid4(), uuid.uuid4(), None, None, same_micro) for _ in range(250)]
    rows += [
        (uuid.uuid4(), uuid.uuid4(), None, None, second + timedelta(microseconds=n))
        for n in range(PAGE)
    ]
    ch.execute(
        "INSERT INTO tracer_eval_logger "
        "(id, trace_id, observation_span_id, trace_session_id, _peerdb_synced_at) "
        "VALUES",
        rows,
    )
    analytics = _LiveAnalytics(ch)

    refs = _read(analytics, floor=second, ceiling=second + timedelta(seconds=1))

    assert sorted(trace for trace, _, _ in refs) == sorted(str(r[1]) for r in rows)
    # 450 rows in pages of 200: three pages, each one query.
    assert analytics.queries == 3
