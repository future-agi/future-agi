"""A provider call id alone puts voice detail in strict mode without an organization."""

import uuid

import pytest
from rest_framework import status

from model_hub.tests.test_eval_playground_call_recording_gate import RECORDING_URL
from tracer.services.clickhouse.v2.trace_detail_reads import TraceDetailRead
from tracer.tests.test_recording_responses_tracer import (
    DOCS_URL,
    _unknown_organization,
    _with_docs,
)
from tracer.tests.test_simulation_call_recordings import (
    linked_attributes,
    linked_call,
    span_row,
)
from tracer.tests.test_simulation_call_recordings_lists import provider_call_attributes


@pytest.mark.django_db
@pytest.mark.parametrize("source", ["processed-log", "child-raw-log"])
def test_voice_detail_serves_a_provider_id_call_in_strict_mode_if_org_unknown(
    auth_client, observe_project, organization, workspace, monkeypatch, source
):
    trace_id = str(uuid.uuid4())
    provider_id = f"provider-{uuid.uuid4().hex}"
    root = span_row(
        observe_project, _with_docs(linked_attributes(None)), trace_id=trace_id
    )
    child = span_row(
        observe_project,
        provider_call_attributes(provider_id) if source == "child-raw-log" else {},
        trace_id=trace_id,
        parent=root["id"],
    )
    child["observation_type"] = "tts"
    detail = TraceDetailRead(
        project_id=str(observe_project.id),
        spans=(root, child),
        eval_config_ids=(),
        evals=(),
        annotations=(),
        query_count=3,
        elapsed_ms=1.0,
    )
    monkeypatch.setattr("tracer.views.trace.V2AnalyticsQueryService", lambda: object())
    monkeypatch.setattr("tracer.views.trace.read_trace_detail", lambda **_: detail)
    monkeypatch.setattr(
        "tracer.views.trace.ObservabilityService.process_raw_logs",
        lambda *_args, **_kwargs: {
            "call_id": provider_id if source == "processed-log" else None,
            "recording_url": RECORDING_URL,
        },
    )

    def get():
        return auth_client.get(
            "/tracer/trace/voice_call_detail/", {"trace_id": trace_id}
        )

    with monkeypatch.context() as unknown:
        _unknown_organization(unknown)
        response = get()
    assert response.status_code == status.HTTP_200_OK, response.content
    assert b"://" not in response.content
    result = response.json()["result"]
    assert result["trace_id"] == trace_id
    assert result["recording_available"] is False

    # With a matching call in the request's organization, its run decides.
    call = linked_call(organization, workspace, "full")
    call.customer_call_id = provider_id
    call.save(update_fields=["customer_call_id"])
    response = get()
    assert response.status_code == status.HTTP_200_OK, response.content
    kept = response.json()["result"]
    assert kept["recording_available"] is True
    assert kept["recording_url"] == RECORDING_URL
    assert kept["observation_span"][0]["span_attributes"]["docs.page"] == DOCS_URL


@pytest.fixture
def voice_detail_without_root_id(auth_client, observe_project, monkeypatch):
    """Read a voice detail whose root span and processed log name no call."""
    monkeypatch.setattr("tracer.views.trace.V2AnalyticsQueryService", lambda: object())
    monkeypatch.setattr(
        "tracer.views.trace.ObservabilityService.process_raw_logs",
        lambda *_args, **_kwargs: {"call_id": None, "recording_url": RECORDING_URL},
    )

    def get(child_attributes):
        trace_id = str(uuid.uuid4())
        root = span_row(
            observe_project, _with_docs(linked_attributes(None)), trace_id=trace_id
        )
        child = span_row(
            observe_project, child_attributes, trace_id=trace_id, parent=root["id"]
        )
        child["observation_type"] = "tts"
        detail = TraceDetailRead(
            project_id=str(observe_project.id),
            spans=(root, child),
            eval_config_ids=(),
            evals=(),
            annotations=(),
            query_count=3,
            elapsed_ms=1.0,
        )
        monkeypatch.setattr("tracer.views.trace.read_trace_detail", lambda **_: detail)
        response = auth_client.get(
            "/tracer/trace/voice_call_detail/", {"trace_id": trace_id}
        )
        assert response.status_code == status.HTTP_200_OK, response.content
        return response

    return get


@pytest.mark.django_db
def test_voice_detail_keeps_urls_without_a_call_id_if_org_unknown(
    voice_detail_without_root_id, monkeypatch
):
    _unknown_organization(monkeypatch)
    response = voice_detail_without_root_id({})

    result = response.json()["result"]
    assert result["recording_available"] is True
    assert result["recording_url"] == RECORDING_URL
    assert result["observation_span"][0]["span_attributes"]["docs.page"] == DOCS_URL


@pytest.mark.django_db
def test_voice_detail_withholds_urls_when_only_the_child_names_a_withheld_call(
    voice_detail_without_root_id, organization, workspace
):
    provider_id = f"provider-{uuid.uuid4().hex}"
    call = linked_call(organization, workspace, "traces")
    call.customer_call_id = provider_id
    call.save(update_fields=["customer_call_id"])

    response = voice_detail_without_root_id(provider_call_attributes(provider_id))

    assert b"://" not in response.content
    assert response.json()["result"]["recording_available"] is False
