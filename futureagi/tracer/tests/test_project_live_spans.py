"""``project_has_live_span`` and the Observe project's ``has_traces`` on top of it.

The statements themselves run against a real ClickHouse in
``test_span_identity_retire_ch25.py``; here their answers are given.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

import pytest

from tracer.services.clickhouse.v2.project_live_spans import (
    SAMPLE_ROWS,
    project_has_live_span,
)
from tracer.views import project as project_view

pytestmark = pytest.mark.unit

PROJECT = "11111111-1111-4111-8111-111111111111"


def _sample(sampled, identities):
    return {
        "sampled": sampled,
        "identities": identities,
        "first_us": 1_000_001,
        "last_us": 2_000_002,
        "kinds": ["llm"],
        "services": ["api"],
        "traces": ["trace-1", "trace-2"],
    }


def _reader(sample, latest=None):
    """A ``read`` that answers the two statements in turn and keeps them."""
    answers = [[sample], [latest]]
    calls = []

    def read(sql, params):
        calls.append((sql, params))
        return answers[len(calls) - 1]

    return read, calls


def test_no_row_that_looks_live_means_no_live_span():
    read, calls = _reader(_sample(0, 0))
    assert project_has_live_span(read, PROJECT) is False
    assert len(calls) == 1


@pytest.mark.parametrize(
    ("sampled", "identities", "latest", "expected"),
    [
        (3, 2, {"live": 1, "identities": 2}, True),
        # Every sampled span was deleted, and there was no other row to take.
        (3, 2, {"live": 0, "identities": 2}, False),
        # The sample filled up with deleted spans: there may be live ones left.
        (SAMPLE_ROWS, 900, {"live": 0, "identities": 900}, None),
        # A replica that lacks some of the sampled rows proves nothing.
        (3, 2, {"live": 0, "identities": 1}, None),
        (SAMPLE_ROWS, 900, {"live": 5, "identities": 900}, True),
    ],
)
def test_the_latest_version_of_the_sampled_spans_decides(
    sampled, identities, latest, expected
):
    read, calls = _reader(_sample(sampled, identities), latest)
    assert project_has_live_span(read, PROJECT) is expected
    _sql, params = calls[1]
    # Bounded by the sample's own sort-key columns and exact time range.
    assert params == {
        "pid": PROJECT,
        "kinds": ("llm",),
        "services": ("api",),
        "first_us": 1_000_001,
        "last_us": 2_000_002,
        "traces": ("trace-1", "trace-2"),
    }


@pytest.mark.parametrize(
    ("in_rollup", "live", "expected"),
    [
        (True, True, True),
        (True, False, False),
        (False, False, False),
        (True, None, True),
        (True, RuntimeError("too slow"), True),
        (False, RuntimeError("too slow"), None),
    ],
)
def test_project_has_traces_follows_live_spans_and_fails_open(
    in_rollup, live, expected
):
    with (
        patch.object(project_view, "V2AnalyticsQueryService") as service_class,
        patch.object(project_view, "project_has_live_span") as live_span,
    ):
        service = service_class.return_value
        service.supports_per_query_read_settings = True
        service.execute_ch_query.return_value = SimpleNamespace(
            data=[{"present": 1}] if in_rollup else []
        )
        if isinstance(live, Exception):
            live_span.side_effect = live
        else:
            live_span.return_value = live
        assert project_view._project_has_traces(PROJECT) is expected
    assert live_span.call_args.args[1] == PROJECT
