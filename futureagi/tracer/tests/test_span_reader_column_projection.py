"""``columns`` projection on the two span reads the eval FK resolver uses.

The resolver reads ``id`` + ``trace_id`` and must not pay for the wide columns.
Two things make ``columns`` safe, each silent when broken: a name the reader does
not recognise never reaches the SQL, and the projected values are the ones the
full read returns for the same rows (against a real TrajectDB).
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import pytest

from tracer.services.trajectdb.span_reader import TrajectDbSpanReader, get_reader
from tracer.tests._tdb_seed import seed_spans

# Spans a caller would plausibly project: the two the FK resolver needs and
# plain scalars.
_PROJECTED = ["id", "trace_id", "name", "latency_ms", "project_id", "org_id"]


class _NoReads:
    """A client no statement may reach."""

    def __getattr__(self, name):
        raise AssertionError(f"the client was used: {name}")


def _projection_reads():
    """(label, callable) for each read that takes ``columns``."""
    return [
        (
            "list_root_spans_by_trace_ids",
            lambda r, cols: r.list_root_spans_by_trace_ids(
                ["t1"], columns=cols, project_id="p1"
            ),
        ),
        (
            "list_by_ids",
            lambda r, cols: r.list_by_ids(["s1"], columns=cols, project_id="p1"),
        ),
    ]


@pytest.mark.parametrize(
    "label,call", _projection_reads(), ids=lambda v: getattr(v, "__name__", v)
)
@pytest.mark.parametrize(
    "bad", [["trace_id", "not_a_column"], []], ids=["unknown", "empty"]
)
def test_unrecognised_column_raises_before_any_sql_runs(label, call, bad):
    """The allowlist is also the injection guard — caller strings are never
    interpolated, so a name that misses it must not produce a query at all."""
    with pytest.raises(ValueError):
        call(TrajectDbSpanReader(_NoReads()), bad)


def test_root_span_projection_requires_the_trace_id_key():
    with pytest.raises(ValueError, match="trace_id"):
        TrajectDbSpanReader(_NoReads()).list_root_spans_by_trace_ids(
            ["t1"], columns=["id"], project_id="p1"
        )


# ── the projected values against a real TrajectDB ──────────────────────────────


@pytest.fixture(scope="module")
def seeded():
    """Reader + two root spans in their own project."""
    project_id, org_id = str(uuid.uuid4()), str(uuid.uuid4())
    start = datetime(2026, 8, 13, 10, 0, tzinfo=UTC)
    spans = [
        {
            "id": f"span-{uuid.uuid4().hex[:12]}",
            "trace_id": str(uuid.uuid4()),
            "project_id": project_id,
            "org_id": org_id,
            "parent_span_id": "",
            "name": f"root-{n}",
            "observation_type": "llm",
            "status": "OK",
            "start_time": start,
            "end_time": start,
            "latency_ms": 100 + n,
            "created_at": start,
        }
        for n in range(2)
    ]
    seed_spans(spans)
    with get_reader() as reader:
        yield reader, project_id, spans


@pytest.mark.integration
def test_root_span_projection_returns_the_span_values(seeded):
    reader, project_id, spans = seeded
    trace_ids = [s["trace_id"] for s in spans]
    default = reader.list_root_spans_by_trace_ids(trace_ids, project_id=project_id)
    projected = reader.list_root_spans_by_trace_ids(
        trace_ids, project_id=project_id, columns=_PROJECTED
    )
    assert set(projected) == set(trace_ids)
    for trace_id, row in projected.items():
        assert row == {c: getattr(default[trace_id], c) for c in _PROJECTED}


@pytest.mark.integration
def test_list_by_ids_projection_returns_the_span_values(seeded):
    reader, project_id, spans = seeded
    span_ids = [s["id"] for s in spans]
    default = {s.id: s for s in reader.list_by_ids(span_ids, project_id=project_id)}
    projected = reader.list_by_ids(span_ids, project_id=project_id, columns=_PROJECTED)
    assert {r["id"] for r in projected} == set(span_ids)
    for row in projected:
        assert row == {c: getattr(default[row["id"]], c) for c in _PROJECTED}
