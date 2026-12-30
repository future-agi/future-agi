"""The voice call detail's reads share the trace detail's wall.

The detail read and, where a span of the call has stored rows the detail does
not serve, the recording evidence read run under one wall: the trace detail's
(``TRACE_DETAIL_DEADLINE_MS``, 9.5 s). The clock of that wall is a stand-in
here: each read moves it on by the time the read takes, and nothing sleeps.

A detail read of 6.5 s leaves the evidence read the rest of the wall, and the
evidence verdict decides the recordings. A detail read and an evidence read
that together pass the wall answer unavailable.

Each test says in a comment whether it fails on a wall of 6000 ms.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable, Iterator
from types import SimpleNamespace
from typing import Any

import pytest
from django.core.cache import cache
from rest_framework import status

from model_hub.tests.test_eval_playground_call_recording_gate import (
    RECORDING_URL,
    evidence_execute_for,
)
from tracer.services import simulation_recordings
from tracer.services import read_deadlines as read_budget
from tracer.services.trajectdb import trace_detail_reads
from tracer.tests.test_recording_trace_detail_parity import (
    NO_RECORDINGS,
    RECORDINGS,
    RUN_TEST_ID_KEY,
    _marked,
    _run,
)
from tracer.tests.test_simulation_call_recordings import (
    CHILD_ATTRIBUTES,
    linked_attributes,
    span_row,
)
from tracer.views import trace as trace_views

pytestmark = [pytest.mark.integration, pytest.mark.django_db]

# The trace detail's wall, in milliseconds.
WALL_MS = trace_detail_reads.TRACE_DETAIL_DEADLINE_MS
# A detail read longer than 6 s and well inside the wall.
DETAIL_SECONDS = 6.5
# One evidence statement that leaves time on the wall.
STATEMENT_SECONDS = 0.5


@pytest.fixture(autouse=True)
def _fresh_cache() -> Iterator[None]:
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Stop the clock of the read wall (``ReadDeadline``) at 0; a read moves
    ``now[0]`` (seconds) on by the time it takes."""
    now = [0.0]
    monkeypatch.setattr(read_budget, "time", SimpleNamespace(monotonic=lambda: now[0]))
    return now


@pytest.fixture
def voice_detail(
    auth_client: Any,
    observe_project: Any,
    monkeypatch: pytest.MonkeyPatch,
    clock: list[float],
) -> Callable[..., Any]:
    """GET the voice call detail of a call with stored rows the detail does
    not serve, as test_recording_version_evidence_details builds it: its spans,
    as the detail read serves them, name nothing, and the provider log names
    a provider call id no call holds. ``earlier`` is the resource attributes
    of the one earlier row the evidence read finds.

    The detail read takes ``detail_s`` on the clock and records the wall it is
    handed (``deadline_ms``) in ``handed``. Each probe or evidence statement
    is recorded in ``sent`` as ``(sql, params, settings, timeout_ms)`` and
    takes ``statement_s``."""
    monkeypatch.setattr("tracer.views.trace.V2AnalyticsQueryService", lambda: object())
    monkeypatch.setattr(
        "tracer.views.trace.ObservabilityService.process_raw_logs",
        lambda *_args, **_kwargs: {
            "call_id": "provider-call",
            "recording_url": RECORDING_URL,
        },
    )

    def get(
        *,
        earlier: dict[str, Any],
        detail_s: float,
        statement_s: float,
        sent: list,
        handed: list | None = None,
    ) -> Any:
        trace_id = str(uuid.uuid4())
        root = span_row(
            observe_project, linked_attributes(None), span_id="root", trace_id=trace_id
        )
        child = span_row(
            observe_project,
            dict(CHILD_ATTRIBUTES),
            span_id="child",
            trace_id=trace_id,
            parent="root",
        )
        child["observation_type"] = "tts"
        detail = trace_detail_reads.TraceDetailRead(
            project_id=str(observe_project.id),
            spans=(root, child),
            eval_config_ids=(),
            evals=(),
            annotations=(),
            query_count=3,
            elapsed_ms=detail_s * 1000,
            has_unserved_span_rows=True,
        )

        def read_detail(**kwargs: Any) -> Any:
            if handed is not None:
                handed.append(kwargs["deadline_ms"])
            clock[0] += detail_s
            return detail

        answer = evidence_execute_for({trace_id: [({}, {}, earlier)]}, sent)

        def execute(
            sql: str, params: dict[str, Any], settings: dict[str, Any], timeout_ms: int
        ) -> list[dict[str, Any]]:
            rows = answer(sql, params, settings, timeout_ms)
            clock[0] += statement_s
            return rows

        monkeypatch.setattr("tracer.views.trace.read_trace_detail", read_detail)
        monkeypatch.setattr(simulation_recordings, "evidence_execute", execute)
        return auth_client.get(
            "/tracer/trace/voice_call_detail/", {"trace_id": trace_id}
        )

    return get


# Fails on a wall of 6000 ms: with 6.5 s spent, the evidence read is refused
# before its size probe is sent, so the answer is 503, ``handed`` is [6000]
# and ``sent`` is empty.
@pytest.mark.parametrize(
    ("level", "served"), [(NO_RECORDINGS, False), (RECORDINGS, True)]
)
def test_a_detail_read_past_six_seconds_leaves_the_evidence_read_time(
    voice_detail: Callable[..., Any],
    organization: Any,
    workspace: Any,
    level: str,
    served: bool,
) -> None:
    run, _ = _run(organization, workspace, level, calls=0)
    sent: list = []
    handed: list = []

    response = voice_detail(
        earlier=_marked({}, {RUN_TEST_ID_KEY: run.id}),
        detail_s=DETAIL_SECONDS,
        statement_s=STATEMENT_SECONDS,
        sent=sent,
        handed=handed,
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    # One wall for both reads: the detail read was handed it, and the size
    # probe and then the evidence statement were each sent with what was
    # left of it (9.5 s less 6.5 s, then less 0.5 s more).
    assert handed == [WALL_MS]
    timeouts = [entry[3] for entry in sent]
    assert timeouts == [WALL_MS - 6_500, WALL_MS - 7_000]
    assert all(timeout > 0 for timeout in timeouts)
    # The evidence verdict decides the recordings: an earlier row naming a
    # run that keeps none withholds every URL, one naming a run that keeps
    # them serves the call's.
    result = response.json()["result"]
    assert result["recording_available"] is served
    if served:
        assert result["recording_url"] == RECORDING_URL
    else:
        assert "://" not in json.dumps(result, default=str)


# Fails on a wall of 6000 ms at the ``sent`` assertion only: the size probe
# is refused before it is sent. The 503 assertions hold on either wall.
def test_a_detail_and_evidence_read_past_the_wall_answer_unavailable(
    voice_detail: Callable[..., Any], organization: Any, workspace: Any
) -> None:
    unkept, _ = _run(organization, workspace, NO_RECORDINGS, calls=0)
    sent: list = []

    # 6.5 s of detail read, then a size probe of 3.5 s: 10 s on the clock.
    response = voice_detail(
        earlier=_marked({}, {RUN_TEST_ID_KEY: unkept.id}),
        detail_s=DETAIL_SECONDS,
        statement_s=3.5,
        sent=sent,
    )

    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    body = response.json()
    assert body["code"] == "service_unavailable"
    assert "temporarily unavailable" in body["detail"]
    assert "://" not in json.dumps(body, default=str)
    # The size probe was sent with the 3 s left; the wall had passed when it
    # answered, so the evidence statement was never sent.
    assert [entry[3] for entry in sent] == [WALL_MS - 6_500]


# Fails on a wall of 6000 ms.
def test_the_voice_call_detail_wall_is_the_trace_detail_wall() -> None:
    assert trace_views.VOICE_CALL_DETAIL_DEADLINE_MS == WALL_MS
