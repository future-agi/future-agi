"""The Error Feed's latency and tokens per trace, read from the real spans table.

A parent span's time already contains its children's, so a trace's latency is
its root span's, the one the trace list shows. Tokens are the spans' sum.
"""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from tracer.services.clickhouse.v2.span_reader import CHSpanReader
from tracer.tests._ch_seed import seed_ch_spans

# Recent, so the table's retention keeps the rows.
START = datetime.now(UTC).replace(microsecond=0) - timedelta(hours=1)
PROJECT = str(uuid4())


@pytest.fixture(scope="module")
def ch():
    from conftest import (
        _ch_test_apply_v2_schema,
        _ch_test_owned_database,
        _open_ch_test_http_client,
    )

    with _ch_test_owned_database("test_feed_trace_totals_") as database:
        _ch_test_apply_v2_schema(database)
        client = _open_ch_test_http_client(database=database)
        try:
            yield client
        finally:
            client.close()


def _span(trace_id, latency_ms, *, parent="", tokens=(0, 0), at=0, **extra):
    start = START + timedelta(milliseconds=at)
    return {
        "project_id": PROJECT,
        "trace_id": trace_id,
        "id": extra.pop("id", None) or uuid4().hex[:16],
        "parent_span_id": parent,
        "name": "step",
        "status": "OK",
        "observation_type": "unknown",
        "service_name": "svc",
        "start_time": start,
        "end_time": start + timedelta(milliseconds=latency_ms),
        "latency_ms": latency_ms,
        "prompt_tokens": tokens[0],
        "completion_tokens": tokens[1],
        "created_at": START,
        "updated_at": START,
        **extra,
    }


def _totals(ch, *spans):
    seed_ch_spans(spans, client=ch, version_from_created_at=True)
    reader = CHSpanReader.__new__(CHSpanReader)
    reader._client = ch
    trace_id = spans[0]["trace_id"]
    return reader.totals_by_trace_ids([trace_id], [PROJECT])[trace_id]


def test_latency_is_the_root_spans_and_tokens_are_summed(ch):
    trace = str(uuid4())
    root = _span(trace, 8483)
    totals = _totals(
        ch,
        root,
        _span(trace, 8283, parent=root["id"], tokens=(10, 5), at=50),
        _span(trace, 100, parent=root["id"], tokens=(3, 2), at=8340),
    )
    assert totals == (8483, 13, 7)


def test_a_root_written_again_counts_once_at_its_newest_time(ch):
    trace = str(uuid4())
    first = _span(trace, 40, id="root-of-a-long-run")
    again = _span(
        trace,
        900,
        id="root-of-a-long-run",
        created_at=START + timedelta(seconds=5),
    )
    # Two inserts: one alone would already merge the versions as it writes them.
    seed_ch_spans([again], client=ch, version_from_created_at=True)
    assert _totals(ch, first)[0] == 900


def test_of_several_roots_the_newest_gives_the_latency(ch):
    trace = str(uuid4())
    assert _totals(ch, _span(trace, 5000), _span(trace, 700, at=60_000))[0] == 700


def test_a_trace_without_its_root_span_has_no_latency(ch):
    trace = str(uuid4())
    child = _span(trace, 300, parent="kept-elsewhere", tokens=(4, 1))
    assert _totals(ch, child) == (None, 4, 1)
