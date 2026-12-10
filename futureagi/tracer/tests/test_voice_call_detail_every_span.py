"""The voice call detail decides recordings from every span of its trace, and
answers unavailable where a recording lookup fails.

A parentless span of the trace that is neither the conversation root nor one
of its children is read with its attributes and metadata, as the trace detail
reads every span: a link it holds to a call of a run that keeps no
recordings withholds them, and one to a call of a run that keeps them serves
them. A recording lookup that fails leaves the detail unavailable, never
served without its verdict.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable, Iterator
from typing import Any

import pytest
from django.core.cache import cache
from rest_framework import status

from model_hub.tests.test_eval_playground_call_recording_gate import RECORDING_URL
from simulate.utils import recording_visibility
from tracer.services.clickhouse.v2 import trace_detail_reads
from tracer.services.simulation_recordings import RecordingLookupUnavailable
from tracer.tests.test_recording_trace_detail_parity import NO_RECORDINGS, RECORDINGS
from tracer.tests.test_simulation_call_recordings import (
    linked_attributes,
    linked_call,
    span_row,
)

pytestmark = [pytest.mark.integration, pytest.mark.django_db]


@pytest.fixture(autouse=True)
def _fresh_cache() -> Iterator[None]:
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def voice_detail(
    auth_client: Any, observe_project: Any, monkeypatch: pytest.MonkeyPatch
) -> Callable[..., Any]:
    """GET the voice call detail of a call whose conversation root links no
    call; the provider log names a provider call id no call holds. ``other``
    is the attributes of one more parentless span of the trace (an ``llm``
    span, not the root), when given."""
    monkeypatch.setattr("tracer.views.trace.V2AnalyticsQueryService", lambda: object())
    monkeypatch.setattr(
        "tracer.views.trace.ObservabilityService.process_raw_logs",
        lambda *_args, **_kwargs: {
            "call_id": "provider-call",
            "recording_url": RECORDING_URL,
        },
    )

    def get(other: dict[str, Any] | None = None) -> Any:
        trace_id = str(uuid.uuid4())
        root = span_row(
            observe_project, linked_attributes(None), span_id="root", trace_id=trace_id
        )
        spans = [root]
        if other is not None:
            extra = span_row(observe_project, other, span_id="other", trace_id=trace_id)
            extra["observation_type"] = "llm"
            spans.append(extra)
        detail = trace_detail_reads.TraceDetailRead(
            project_id=str(observe_project.id),
            spans=tuple(spans),
            eval_config_ids=(),
            evals=(),
            annotations=(),
            query_count=3,
            elapsed_ms=1.0,
        )
        monkeypatch.setattr(
            "tracer.views.trace.read_trace_detail", lambda **_kwargs: detail
        )
        return auth_client.get(
            "/tracer/trace/voice_call_detail/", {"trace_id": trace_id}
        )

    return get


def test_a_parentless_span_linking_a_call_without_recordings_withholds_them(
    voice_detail: Callable[..., Any], organization: Any, workspace: Any
) -> None:
    call = linked_call(organization, workspace, NO_RECORDINGS)

    response = voice_detail(linked_attributes(call.id))

    assert response.status_code == status.HTTP_200_OK, response.content
    result = response.json()["result"]
    assert "://" not in json.dumps(result, default=str)
    assert result["recording_available"] is False


def test_a_parentless_span_linking_a_call_with_recordings_serves_them(
    voice_detail: Callable[..., Any], organization: Any, workspace: Any
) -> None:
    call = linked_call(organization, workspace, RECORDINGS)

    response = voice_detail(linked_attributes(call.id))

    assert response.status_code == status.HTTP_200_OK, response.content
    result = response.json()["result"]
    assert result["recording_available"] is True
    assert result["recording_url"] == RECORDING_URL


def test_a_failed_recording_lookup_leaves_the_detail_unavailable(
    voice_detail: Callable[..., Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    def unavailable(*_args: Any, **_kwargs: Any) -> Any:
        raise RecordingLookupUnavailable("recording lookup unavailable")

    monkeypatch.setattr(recording_visibility, "resolve_provider_call_ids", unavailable)

    response = voice_detail()

    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
