# ruff: noqa: F811 -- imported pytest fixture
"""The run-evals statement executed on the test ClickHouse.

An eval of a session inside the run's window counts when it is written after
the window ends, up to EVAL_LATE_DAYS past the end. Rows from that bound on,
and rows of sessions the run did not keep, do not count.
"""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest

from tracer.services.clickhouse.query_builders.eval_metrics import PASS_FAIL
from tracer.services.clickhouse.v2.query_builders import run_session_evals
from tracer.tests.test_derived_metric_clickhouse import (  # noqa: F401
    metric_ch,
    seed_span,
)

START = datetime(2026, 10, 1, tzinfo=UTC)
END = datetime(2026, 10, 8, tzinfo=UTC)


def _eval_row(client, config_id, when, passed, *, session_id=None, trace_id=None):
    """One pass/fail eval row on a session, or on a trace when ``trace_id``."""
    client.execute(
        """INSERT INTO tracer_eval_logger_v2 (id, custom_eval_config_id,
        trace_id, trace_session_id, target_type, created_at, updated_at,
        _version, output_bool)
        VALUES (%(id)s, %(config)s, %(trace)s, %(session)s, %(target_type)s,
        %(at)s, %(at)s, 1, %(passed)s)""",
        {
            "id": str(uuid4()),
            "config": str(config_id),
            "trace": str(trace_id) if trace_id else None,
            "session": str(session_id) if session_id else None,
            "target_type": "trace" if trace_id else "session",
            "at": when.strftime("%Y-%m-%d %H:%M:%S.%f"),
            "passed": passed,
        },
    )


def test_an_eval_written_after_the_window_of_a_session_in_it_is_counted(metric_ch):
    project, config = uuid4(), uuid4()
    kept, other, trace = uuid4(), uuid4(), uuid4()
    scope = SimpleNamespace(project=project, organization=uuid4())
    # Both sessions have a span inside the window; the run kept only one.
    span_at = datetime(2026, 10, 3, 12, tzinfo=UTC)
    seed_span(metric_ch, scope, "kept-span", kept, uuid4(), span_at, trace_id=trace)
    seed_span(metric_ch, scope, "other-span", other, uuid4(), span_at)
    inside = datetime(2026, 10, 5, 9, tzinfo=UTC)
    late = datetime(2026, 10, 10, 9, tzinfo=UTC)
    later = datetime(2026, 10, 12, 9, tzinfo=UTC)
    bound = END + timedelta(days=run_session_evals.EVAL_LATE_DAYS)
    # Counted: one eval inside the window, then one on the session and one on
    # its trace written after the window ends.
    _eval_row(metric_ch, config, inside, 1, session_id=kept)
    _eval_row(metric_ch, config, late, 1, session_id=kept)
    _eval_row(metric_ch, config, later, 0, trace_id=trace)
    # Not counted: rows written at the late-eval bound, and a late eval of
    # the session the run did not keep.
    _eval_row(metric_ch, config, bound, 0, session_id=kept)
    _eval_row(metric_ch, config, bound, 0, trace_id=trace)
    _eval_row(metric_ch, config, late, 0, session_id=other)

    sql, params = run_session_evals.run_session_evals_query(
        project, config, PASS_FAIL, [str(kept)], START, END
    )
    rows, columns = metric_ch.execute(sql, params, with_column_types=True)
    names = [name for name, _ in columns]
    found = [dict(zip(names, row, strict=True)) for row in rows]

    [session] = [row for row in found if row["session_id"] is not None]
    assert session["session_id"] == str(kept)
    assert int(session["units"]) == 3
    assert session["value"] == pytest.approx(200 / 3)
    days = {
        str(row["day"])[:10]: (row["value"], int(row["units"]))
        for row in found
        if row["day"] is not None
    }
    assert days == {
        "2026-10-05": (100.0, 1),
        "2026-10-10": (100.0, 1),
        "2026-10-12": (0.0, 1),
    }
    [overall] = [r for r in found if r["session_id"] is None and r["day"] is None]
    assert int(overall["units"]) == 3
    assert overall["value"] == pytest.approx(200 / 3)
