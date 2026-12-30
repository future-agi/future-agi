"""Discovery/repair probes on an owned CH25 sidecar, plus fail-closed contracts.

Set FI_METRIC_CHANGES_TEST_NATIVE_PORT for live probes. Each test owns a fresh
database. Small fixtures prove semantics, NOT the T14/T17 production throughput
or 24-hour staleness gate. No test uses the app database or production clients.
"""

from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from tracer.selectors.eval_tasks import continuous_candidates as arrivals
from tracer.services import read_deadlines as read_budget
from tracer.services.derived_metrics import changes
from tracer.services.derived_metrics.changes import (
    Dependency,
    ReconciliationCheckpoint,
    SourceKey,
    discover_changes,
    ns,
)

NOW = datetime(2026, 10, 29, 12, tzinfo=UTC)
OLD = NOW - timedelta(days=30)
SCHEMA = Path(__file__).resolve().parents[1] / "services/clickhouse/v2/schema"


class Analytics:
    supports_per_query_read_settings = True

    def __init__(self, client):
        self.client, self.calls, self.query_ids, self.server_caps = client, [], [], []

    def execute_ch_query(
        self, query, params, *, timeout_ms, settings, server_execution_cap_ms=None
    ):
        query_id = "metric-b04-" + uuid4().hex
        self.calls.append((query, params, settings))
        self.query_ids.append(query_id)
        self.server_caps.append(server_execution_cap_ms)
        data, columns = self.client.execute(
            query,
            params,
            with_column_types=True,
            settings={
                **settings,
                "max_execution_time": max(
                    0.001, (server_execution_cap_ms or timeout_ms) / 1000
                ),
            },
            query_id=query_id,
        )
        return SimpleNamespace(
            data=[dict(zip((c[0] for c in columns), row, strict=True)) for row in data]
        )


LEGACY_PROBE = "FROM tracer_eval_logger FINAL"
UNDATED_EVENTS = {
    "metric_eval_arrival_rows_skipped",
    "metric_eval_arrival_probe_unavailable",
}


class EmptyAnalytics:
    supports_per_query_read_settings = True

    def __init__(self, rows=(), fail_on=None):
        self.rows, self.calls, self.fail_on = list(rows), [], fail_on

    def execute_ch_query(
        self, query, params, *, server_execution_cap_ms=None, **kwargs
    ):
        self.calls.append(
            (
                query,
                params,
                {**kwargs, "server_execution_cap_ms": server_execution_cap_ms},
            )
        )
        if server_execution_cap_ms is None:
            raise AssertionError("metric reads must be server-capped")
        if len(self.calls) == self.fail_on:
            raise TimeoutError("unavailable fixture")
        return SimpleNamespace(data=self.rows)


PAGED_EVAL_READ = "ORDER BY arrival_order, relation_id"


@pytest.fixture
def probe_clock(monkeypatch):
    """One fake monotonic clock behind every metric read-budget check."""
    clock = SimpleNamespace(value=1000.0)
    fake_time = SimpleNamespace(monotonic=lambda: clock.value)
    for module in (changes, arrivals, read_budget):
        monkeypatch.setattr(module, "time", fake_time)
    return clock


class ClockedReads(EmptyAnalytics):
    """Statements take fake time; the server stops the probe at its cap."""

    def __init__(self, clock, *, probe_seconds=0.0, first_read_seconds=0.0):
        super().__init__()
        self.clock = clock
        self.probe_seconds = probe_seconds
        self.first_read_seconds = first_read_seconds

    def execute_ch_query(self, query, params, **kwargs):
        result = super().execute_ch_query(query, params, **kwargs)
        if LEGACY_PROBE in query:
            # Stopped at its cap, its reply lands just after that wall.
            cap = self.calls[-1][2]["server_execution_cap_ms"] / 1000
            self.clock.value += min(self.probe_seconds, cap + 0.001)
        elif len(self.calls) == 1:
            self.clock.value += self.first_read_seconds
        return result


def exhaustive_discovery(analytics, budget):
    """An initial eval window, the only one that runs the legacy probe."""
    return discover_changes(
        analytics,
        org_id=str(uuid4()),
        project_id=str(uuid4()),
        committed_attempts=(),
        watermark_ns=ns(NOW),
        eval_watermark_ns=0,
        remap_cursor_ns=ns(NOW),
        ceiling=NOW + timedelta(seconds=1),
        eval_config_ids=(str(uuid4()),),
        budget=budget,
    )


def probe_options(analytics):
    return [options for query, _, options in analytics.calls if LEGACY_PROBE in query]


@pytest.mark.unit
def test_candidate_cap_overflow_is_not_a_partial_success(monkeypatch):
    monkeypatch.setattr(changes, "MAX_KEYS", 1)
    with pytest.raises(arrivals.ContinuousCandidateOverflow):
        changes._limit((SourceKey("a", "s"), SourceKey("b", "s")))


class SweepAnalytics(EmptyAnalytics):
    """Answers the day-range probe; every page statement returns no rows."""

    def __init__(self, first_day, last_day):
        super().__init__()
        self.days = (first_day, last_day)

    def execute_ch_query(self, query, params, **kwargs):
        self.calls.append((query, params, kwargs))
        if "min(start_time)" in query:
            first, last = self.days
            rows = [{"first_day": first, "last_day": last, "source_rows": 9}]
            return SimpleNamespace(data=rows)
        return SimpleNamespace(data=[])


@pytest.mark.unit
@pytest.mark.parametrize(
    "kwargs",
    [
        {"phase": "sources", "after": ("a", "b")},
        {"phase": "dependencies", "after": ("a",)},
        {"phase": "units", "day": date(2026, 1, 1), "last_day": date(2026, 1, 2)},
        {"phase": "sources", "day": date(2026, 1, 1)},
        {"phase": "nope"},
    ],
)
def test_invalid_checkpoint_shapes_are_rejected(kwargs):
    with pytest.raises(ValueError):
        ReconciliationCheckpoint(NOW, **kwargs)


@pytest.mark.unit
def test_dependency_payload_keeps_complete_membership_but_no_publication_identity():
    value = Dependency("t", "s", "raw-session", "session", "raw-user", "user", OLD)
    assert value.key == SourceKey("t", "s")
    assert value.payload()["canonical_user_id"] == "user"
    assert not {"generation", "attempt_id", "_version"} & value.payload().keys()


