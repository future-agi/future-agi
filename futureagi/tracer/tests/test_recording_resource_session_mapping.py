"""The eval playground's session mapping reads the simulation mark and run
references a span holds only in its resource attributes.

In an organization whose runs hold no call, a session whose trace is marked
only in the resource attributes of its spans, with the run it names, is read
without any recording URL where that run keeps no recordings, and as it is
where the run keeps them. The marks are read by the gate and never served.
On the ClickHouse read source, a span whose events do not decode keeps its
resource attributes, so a mark held only there still decides it.
"""

from __future__ import annotations

import json
import uuid
from dataclasses import replace
from types import SimpleNamespace
from typing import Any

import pytest

from model_hub.utils.eval_playground_span_context import (
    span_attributes_for_run,
    span_recordings_withheld,
)
from tracer.services.simulation_recordings import recording_resource_marks
from tracer.tests.test_recording_trace_detail_parity import (
    NO_RECORDINGS,
    RECORDINGS,
    RUN_TEST_ID_KEY,
    _assert_strict,
    _content,
    _marked,
    _run,
    _text,
    _url_count,
)
from tracer.tests.test_simulation_call_recordings import (  # noqa: F401
    CHILD_ATTRIBUTES,
    ch_span,
    stored_rows_are_served,
)

pytestmark = [pytest.mark.integration, pytest.mark.django_db]


def _span(
    attributes: dict, resources: dict | None, trace_id: str | None
) -> SimpleNamespace:
    return SimpleNamespace(
        span_attributes=dict(attributes),
        metadata={},
        resource_attributes=dict(resources or {}),
        trace_id=trace_id,
    )


def _session_mapping(organization: Any, spans: list[SimpleNamespace]) -> list[str]:
    """What the session mapping resolves for each span of a session: the
    spans primed as ``_ordered_trace_spans`` primes a trace, then each read
    as ``_resolve_span_path`` reads it."""
    from tracer.utils import eval as eval_utils

    with span_recordings_withheld(organization):
        eval_utils._prime_span_attributes_gate(spans)
        return [_text(eval_utils._gated_span_attributes(span)) for span in spans]


@pytest.fixture(autouse=True)
def _plain_accessor(monkeypatch):
    monkeypatch.setattr(
        "tracer.utils.attribute_accessor.get_span_attributes",
        lambda span: dict(span.span_attributes),
    )


@pytest.mark.parametrize("trace_id", [None, "trace-1"])
def test_a_session_marked_only_in_resources_of_a_run_without_recordings_serves_no_url(
    organization, workspace, trace_id
):
    unkept, _ = _run(organization, workspace, NO_RECORDINGS, calls=0)
    marks = _marked({}, {RUN_TEST_ID_KEY: unkept.id})
    spans = [
        _span(_content(), marks, trace_id),
        _span(CHILD_ATTRIBUTES, None, trace_id),
    ]

    served = _session_mapping(organization, spans)

    _assert_strict("session.root", served[0])
    if trace_id is not None:
        # A trace is gated as a whole: its child span is read without them too.
        _assert_strict("session.child", served[1])


@pytest.mark.parametrize("trace_id", [None, "trace-1"])
def test_a_session_marked_only_in_resources_of_a_run_with_recordings_is_served(
    organization, workspace, trace_id
):
    kept, _ = _run(organization, workspace, RECORDINGS, calls=0)
    marks = _marked({}, {RUN_TEST_ID_KEY: kept.id})
    spans = [
        _span(_content(), marks, trace_id),
        _span(CHILD_ATTRIBUTES, None, trace_id),
    ]

    served = _session_mapping(organization, spans)

    assert _url_count(served[0]) == _url_count(_text(_content()))
    assert _url_count(served[1]) == _url_count(_text(CHILD_ATTRIBUTES))


def test_the_resource_marks_are_not_served_in_the_session_mapping(
    organization, workspace
):
    unkept, _ = _run(organization, workspace, NO_RECORDINGS, calls=0)
    marks = _marked({}, {RUN_TEST_ID_KEY: unkept.id})

    served = _session_mapping(organization, [_span(_content(), marks, "trace-1")])

    assert str(unkept.id) not in served[0]


def test_span_attributes_for_run_reads_the_resource_marks_it_is_given(
    organization, workspace
):
    unkept, _ = _run(organization, workspace, NO_RECORDINGS, calls=0)
    kept, _ = _run(organization, workspace, RECORDINGS, calls=0)
    attributes = _content()

    def marks(run: Any) -> dict | None:
        return recording_resource_marks(_marked({}, {RUN_TEST_ID_KEY: run.id}))

    # With no resource marks the span names nothing.
    assert span_attributes_for_run(attributes, organization) is attributes
    assert (
        span_attributes_for_run(attributes, organization, span_resource=marks(kept))
        is attributes
    )
    served = span_attributes_for_run(
        attributes, organization, span_resource=marks(unkept)
    )
    _assert_strict("span_attributes", _text(served))


@pytest.mark.usefixtures("stored_rows_are_served")
@pytest.mark.parametrize(
    ("level", "withheld"), [(NO_RECORDINGS, True), (RECORDINGS, False)]
)
def test_a_clickhouse_span_with_unreadable_events_keeps_its_resource_marks(
    organization: Any,
    workspace: Any,
    monkeypatch: pytest.MonkeyPatch,
    level: str,
    withheld: bool,
) -> None:
    """On the ClickHouse read source a span is built from its row
    (``_construct_from_chspan``): events that do not decode leave its
    resource attributes read, so a mark held only there still decides it."""
    from tracer.services.clickhouse.v2.eval_loader import eval_read_source
    from tracer.utils import eval as eval_utils

    run, _ = _run(organization, workspace, level, calls=0)
    trace = SimpleNamespace(id=str(uuid.uuid4()), project_id=str(uuid.uuid4()))
    row = replace(
        ch_span(trace.id, trace.project_id, _content(), "{}"),
        span_events="[{not json",
        resource_attrs=json.dumps(_marked({}, {RUN_TEST_ID_KEY: run.id})),
    )

    class Reader:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def list_by_trace(self, trace_id, *, include_heavy, project_id=None):
            assert (trace_id, project_id) == (trace.id, trace.project_id)
            return [row]

    monkeypatch.setattr("tracer.services.clickhouse.v2.get_reader", Reader)

    with eval_read_source("clickhouse"), span_recordings_withheld(organization):
        (span,) = eval_utils._ordered_trace_spans(trace)
        served = _text(eval_utils._gated_span_attributes(span))

    # The events alone are blanked.
    assert span.span_events == []
    if withheld:
        _assert_strict("session.clickhouse", served)
    else:
        assert _url_count(served) == _url_count(_text(_content()))
