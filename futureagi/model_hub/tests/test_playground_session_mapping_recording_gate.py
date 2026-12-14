"""The eval playground's session mapping decides each trace's recordings by
every stored row of it, as the trace id path decides its trace context.

A superseded or deleted row of a trace that is not served (its spans are read
``FINAL``) and holds a link, a mark or a call id naming no call withholds the
recordings of the spans served from that trace; a failed evidence read hands
nothing over.
"""

from __future__ import annotations

import json
import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from model_hub.tests.test_eval_playground_call_recording_gate import _create_call
from model_hub.tests.test_eval_playground_session_scope_db import (  # noqa: F401
    preview,
    projects,
)
from model_hub.tests.test_playground_trace_context_recording_gate import (
    _evidence_execute_with_resource_probe,
)
from model_hub.utils.eval_playground_span_context import (
    TraceSpansUnavailable,
    span_recordings_withheld,
)
from tracer.tests.test_simulation_call_recordings import (
    CHILD_ATTRIBUTES,
    RECORDING_URL,
    ch_span,
)

pytestmark = pytest.mark.django_db


@pytest.fixture
def sim_call(organization, workspace):
    return _create_call(organization, workspace)


@pytest.fixture
def level(monkeypatch):
    def set_level(value: str) -> None:
        monkeypatch.setattr(
            "simulate.services.harness_evals.harness_artifact_level",
            lambda run_test_id: value,
        )

    return set_level


def _trace(metadata: dict | None = None) -> SimpleNamespace:
    return SimpleNamespace(
        id=str(uuid.uuid4()),
        project_id=str(uuid.uuid4()),
        metadata=metadata or {},
    )


def _served(
    monkeypatch: pytest.MonkeyPatch,
    organization: Any,
    trace: SimpleNamespace,
    stored_rows: list[tuple],
    sent: list | None = None,
) -> str:
    """The served span of ``trace`` (one unlinked ClickHouse row, read
    ``FINAL``) as the session mapping resolves it, where every stored row of
    the trace is ``stored_rows``."""
    from tracer.services.clickhouse.v2.eval_loader import eval_read_source
    from tracer.utils import eval as eval_utils

    row = ch_span(trace.id, trace.project_id, CHILD_ATTRIBUTES, "{}")

    class Reader:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def list_by_trace(self, trace_id, *, include_heavy, project_id=None):
            assert (trace_id, project_id) == (trace.id, trace.project_id)
            return [row]

    monkeypatch.setattr("tracer.services.clickhouse.v2.get_reader", Reader)
    monkeypatch.setattr(
        "tracer.services.simulation_recordings.evidence_execute",
        _evidence_execute_with_resource_probe({trace.id: stored_rows}, sent=sent),
    )
    with eval_read_source("clickhouse"), span_recordings_withheld(organization):
        (span,) = eval_utils._ordered_trace_spans(trace)
        return json.dumps(eval_utils._gated_span_attributes(span))


def _live_row() -> tuple:
    return (CHILD_ATTRIBUTES, {}, {})


def test_a_superseded_row_linking_a_withheld_call_withholds_the_session_span(
    monkeypatch, organization, sim_call, level
):
    from tracer.services.simulation_visibility import SIMULATION_MARK_KEY

    level("traces")
    trace = _trace()

    served = _served(
        monkeypatch,
        organization,
        trace,
        [_live_row(), ({SIMULATION_MARK_KEY: str(sim_call.id)}, {}, {})],
    )

    assert RECORDING_URL not in served
    assert "://" not in served
    assert "alloy" in served


def test_a_superseded_row_linking_a_kept_call_leaves_the_session_span(
    monkeypatch, organization, sim_call, level
):
    from tracer.services.simulation_visibility import SIMULATION_MARK_KEY

    level("full")
    trace = _trace()

    served = _served(
        monkeypatch,
        organization,
        trace,
        [_live_row(), ({SIMULATION_MARK_KEY: str(sim_call.id)}, {}, {})],
    )

    assert RECORDING_URL in served


def test_a_superseded_row_naming_no_call_withholds_the_session_span(
    monkeypatch, organization, sim_call, level
):
    from tracer.services.simulation_visibility import SIMULATION_MARK_KEY

    level("full")
    trace = _trace()

    served = _served(
        monkeypatch,
        organization,
        trace,
        [_live_row(), ({SIMULATION_MARK_KEY: str(uuid.uuid4())}, {}, {})],
    )

    assert "://" not in served


def test_a_resource_only_mark_on_another_row_withholds_without_org_calls(
    monkeypatch, organization
):
    from tracer.services.simulation_recordings import _MARK_ORIGIN, _MARK_PREFIX

    # The organization has no simulation call: only the resource probe starts
    # the evidence read.
    trace = _trace()
    sent: list = []

    served = _served(
        monkeypatch,
        organization,
        trace,
        [_live_row(), ({}, {}, {_MARK_PREFIX + _MARK_ORIGIN: "simulation"})],
        sent=sent,
    )

    assert "://" not in served
    assert any("AS ev_resource_mark" in sql for sql, *_ in sent)


def test_the_trace_row_metadata_link_withholds_the_session_span(
    monkeypatch, organization, sim_call, level
):
    from tracer.services.simulation_visibility import SIMULATION_MARK_KEY

    level("traces")
    trace = _trace({SIMULATION_MARK_KEY: str(sim_call.id)})

    served = _served(monkeypatch, organization, trace, [_live_row()])

    assert "://" not in served


def test_a_trace_over_the_evidence_bound_is_served_strict(
    monkeypatch, organization, sim_call, level
):
    from tracer.services import simulation_recordings

    level("full")
    monkeypatch.setattr(simulation_recordings, "EVIDENCE_MAX_ROWS", 1)
    trace = _trace()

    served = _served(monkeypatch, organization, trace, [_live_row(), ({}, {}, {})])

    assert "://" not in served
    assert "alloy" in served


def test_a_failed_evidence_read_hands_nothing_over(monkeypatch, organization, sim_call):
    from tracer.services.clickhouse.read_budget import ReadDeadlineExceeded
    from tracer.services.clickhouse.v2.eval_loader import eval_read_source
    from tracer.utils import eval as eval_utils

    trace = _trace()
    row = ch_span(trace.id, trace.project_id, CHILD_ATTRIBUTES, "{}")

    class Reader:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def list_by_trace(self, trace_id, *, include_heavy, project_id=None):
            return [row]

    def unavailable(sql, params, settings, timeout_ms):
        raise ReadDeadlineExceeded("read deadline exceeded")

    monkeypatch.setattr("tracer.services.clickhouse.v2.get_reader", Reader)
    monkeypatch.setattr(
        "tracer.services.simulation_recordings.evidence_execute", unavailable
    )
    with eval_read_source("clickhouse"), span_recordings_withheld(organization):
        with pytest.raises(TraceSpansUnavailable):
            eval_utils._ordered_trace_spans(trace)


def test_the_view_refuses_a_session_whose_recordings_cannot_be_checked(
    preview,  # noqa: F811
    projects,  # noqa: F811
):
    own, _ = projects
    preview.session_in(own)
    preview.process_mapping.side_effect = TraceSpansUnavailable("span_limit_exceeded")

    response = preview.post()

    assert response.status_code == 400
    assert "could not be read" in str(response.data)
    assert "span_limit_exceeded" not in str(response.data)
    preview.run_eval.assert_not_called()
