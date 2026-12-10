"""The span detail by its bare id and the voice call detail read every stored
version of the spans of their trace for its recording verdict, as the trace
detail and the lists do.

The detail read serves the latest version of each span. Where a span of the
trace also has a superseded or deleted stored row, the evidence of every
stored row is read (not its content): an earlier version naming a run that
keeps no recordings withholds them, one naming a run that keeps them serves
them, and a read that fails leaves the detail unavailable. A trace with no
such row reads no evidence. In each case the latest version names nothing,
and the organization has runs and no call.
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
from tracer.services.clickhouse.v2 import trace_detail_reads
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
from tracer.tests.test_simulation_call_recordings import (
    CHILD_ATTRIBUTES,
    linked_attributes,
    span_row,
)
from tracer.views import observation_span as span_views

pytestmark = [pytest.mark.integration, pytest.mark.django_db]


@pytest.fixture(autouse=True)
def _fresh_cache() -> Iterator[None]:
    cache.clear()
    yield
    cache.clear()


def _evidence(
    monkeypatch: pytest.MonkeyPatch,
    trace_id: str,
    earlier: dict[str, Any] | None,
    sent: list | None = None,
) -> None:
    """The evidence read of ``trace_id`` finds one earlier stored row whose
    resource attributes are ``earlier``; with ``None`` it finds no row of the
    trace, so the read fails."""
    rows: dict[str, list[Any]] = {}
    if earlier is not None:
        rows[trace_id] = [({}, {}, earlier)]
    monkeypatch.setattr(
        simulation_recordings, "evidence_execute", evidence_execute_for(rows, sent)
    )


# --- The span detail by its bare id ----------------------------------------------


@pytest.fixture
def span_detail(
    auth_client: Any, observe_project: Any, monkeypatch: pytest.MonkeyPatch
) -> Callable[..., Any]:
    """GET the span detail of a root span by its bare id. The detail read holds
    the latest version of the span, which names nothing; ``unserved`` says
    whether the trace has stored rows it does not serve, and ``earlier`` is
    the resource attributes of the one earlier row the evidence read finds
    (``_evidence``)."""
    monkeypatch.setattr(span_views, "V2AnalyticsQueryService", lambda: object())

    def get(
        *,
        unserved: bool,
        earlier: dict[str, Any] | None = None,
        sent: list | None = None,
    ) -> Any:
        trace_id = str(uuid.uuid4())
        root = span_row(observe_project, _content(), trace_id=trace_id)
        root["metadata_json"] = "{}"
        detail = SimpleNamespace(
            spans=[root],
            evals=[],
            resource_json_by_span={},
            has_unserved_span_rows=unserved,
        )
        monkeypatch.setattr(
            trace_detail_reads, "read_span_detail", lambda _d=detail, **_k: _d
        )
        _evidence(monkeypatch, trace_id, earlier, sent)
        return auth_client.get(f"/tracer/observation-span/{root['id']}/")

    return get


def test_span_detail_withholds_recordings_an_earlier_version_names(
    span_detail: Callable[..., Any], organization: Any, workspace: Any
) -> None:
    unkept, _ = _run(organization, workspace, NO_RECORDINGS, calls=0)

    control = span_detail(unserved=False)
    assert control.status_code == status.HTTP_200_OK, control.data
    assert _url_count(_text(control.data["result"])) > 0

    response = span_detail(
        unserved=True, earlier=_marked({}, {RUN_TEST_ID_KEY: unkept.id})
    )

    assert response.status_code == status.HTTP_200_OK, response.data
    _assert_strict("span_detail", _text(response.data["result"]))


def test_span_detail_serves_recordings_an_earlier_version_keeps(
    span_detail: Callable[..., Any], organization: Any, workspace: Any
) -> None:
    kept, _ = _run(organization, workspace, RECORDINGS, calls=0)
    baseline = _url_count(_text(span_detail(unserved=False).data["result"]))
    assert baseline > 0
    sent: list = []

    response = span_detail(
        unserved=True, earlier=_marked({}, {RUN_TEST_ID_KEY: kept.id}), sent=sent
    )

    assert response.status_code == status.HTTP_200_OK, response.data
    # The evidence of the earlier version was read, and kept the recordings.
    assert sent
    assert _url_count(_text(response.data["result"])) >= baseline


def test_span_detail_is_unavailable_when_the_version_evidence_read_fails(
    span_detail: Callable[..., Any], organization: Any, workspace: Any
) -> None:
    _run(organization, workspace, NO_RECORDINGS, calls=0)

    response = span_detail(unserved=True, earlier=None)

    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE


def test_span_detail_reads_no_version_evidence_without_unserved_rows(
    span_detail: Callable[..., Any], organization: Any, workspace: Any
) -> None:
    unkept, _ = _run(organization, workspace, NO_RECORDINGS, calls=0)
    sent: list = []

    response = span_detail(
        unserved=False,
        earlier=_marked({}, {RUN_TEST_ID_KEY: unkept.id}),
        sent=sent,
    )

    assert response.status_code == status.HTTP_200_OK, response.data
    assert sent == []
    assert _url_count(_text(response.data["result"])) > 0


# --- The voice call detail -------------------------------------------------------


@pytest.fixture
def voice_detail(
    auth_client: Any, observe_project: Any, monkeypatch: pytest.MonkeyPatch
) -> Callable[..., Any]:
    """GET the voice call detail of a call whose spans, as the detail read
    serves them, name nothing; the provider log names a provider call id no
    call holds. ``unserved``, ``earlier`` and ``sent`` as for
    ``span_detail``."""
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
        unserved: bool,
        earlier: dict[str, Any] | None = None,
        sent: list | None = None,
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
            elapsed_ms=1.0,
            has_unserved_span_rows=unserved,
        )
        monkeypatch.setattr(
            "tracer.views.trace.read_trace_detail", lambda **_kwargs: detail
        )
        _evidence(monkeypatch, trace_id, earlier, sent)
        return auth_client.get(
            "/tracer/trace/voice_call_detail/", {"trace_id": trace_id}
        )

    return get


def test_voice_call_detail_withholds_recordings_an_earlier_version_names(
    voice_detail: Callable[..., Any], organization: Any, workspace: Any
) -> None:
    unkept, _ = _run(organization, workspace, NO_RECORDINGS, calls=0)

    response = voice_detail(
        unserved=True, earlier=_marked({}, {RUN_TEST_ID_KEY: unkept.id})
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    result = response.json()["result"]
    assert "://" not in json.dumps(result, default=str)
    assert result["recording_available"] is False


def test_voice_call_detail_serves_recordings_an_earlier_version_keeps(
    voice_detail: Callable[..., Any], organization: Any, workspace: Any
) -> None:
    kept, _ = _run(organization, workspace, RECORDINGS, calls=0)
    sent: list = []

    response = voice_detail(
        unserved=True, earlier=_marked({}, {RUN_TEST_ID_KEY: kept.id}), sent=sent
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    # The evidence of the earlier version was read, and kept the recordings.
    assert sent
    result = response.json()["result"]
    assert result["recording_available"] is True
    assert result["recording_url"] == RECORDING_URL


def test_voice_call_detail_is_unavailable_when_the_version_evidence_read_fails(
    voice_detail: Callable[..., Any], organization: Any, workspace: Any
) -> None:
    _run(organization, workspace, NO_RECORDINGS, calls=0)

    response = voice_detail(unserved=True, earlier=None)

    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE


def test_voice_call_detail_reads_no_version_evidence_without_unserved_rows(
    voice_detail: Callable[..., Any], organization: Any, workspace: Any
) -> None:
    unkept, _ = _run(organization, workspace, NO_RECORDINGS, calls=0)
    sent: list = []

    response = voice_detail(
        unserved=False,
        earlier=_marked({}, {RUN_TEST_ID_KEY: unkept.id}),
        sent=sent,
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    assert sent == []
    assert response.json()["result"]["recording_url"] == RECORDING_URL
