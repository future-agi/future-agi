"""Tests for recording-visibility enforcement on TraceView create and update."""

from __future__ import annotations

from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from rest_framework import status
from rest_framework.response import Response
from rest_framework.test import APIRequestFactory
from rest_framework.viewsets import ModelViewSet

from tracer.services.simulation_recordings import TraceEvidenceUnavailable
from tracer.views.trace import TraceView

pytestmark = pytest.mark.unit

TRACE_ID = "11111111-1111-4111-8111-111111111111"
PROJECT_A = "22222222-2222-4222-8222-222222222222"
PROJECT_B = "33333333-3333-4333-8333-333333333333"
RECORDING_URL = "https://recordings.example.com/calls/sample-call.wav"


class _FakeTraceInstance:
    def __init__(self, *, project_id: str, metadata: dict | None):
        self.id = TRACE_ID
        self.project_id = project_id
        self.metadata = metadata
        self.input = {"audio_url": RECORDING_URL}
        self.output = {"summary": f"See {RECORDING_URL}"}
        self.error = None
        self.saved_update_fields: list[list[str]] = []

    def refresh_from_db(self) -> None:
        return None

    def save(self, *, update_fields=None) -> None:
        self.saved_update_fields.append(list(update_fields or []))


def _make_request(method: str, data: dict):
    factory = APIRequestFactory()
    req = getattr(factory, method)("/tracer/trace/", data, format="json")
    req.organization = SimpleNamespace(id="org-1")
    return req


@pytest.mark.parametrize("withheld", [True, False])
def test_update_metadata_replace_honours_pre_write_recording_gate(withheld: bool):
    instance = _FakeTraceInstance(
        project_id=PROJECT_A,
        metadata={"call_execution_id": "call-1"},
    )
    view = TraceView()
    request = _make_request("patch", {"metadata": {}})

    def _fake_super_update(_self, _req, *_args, **_kwargs):
        instance.metadata = {}
        return Response(
            {
                "id": TRACE_ID,
                "project": PROJECT_A,
                "metadata": {},
                "input": dict(instance.input),
                "output": dict(instance.output),
            },
            status=status.HTTP_200_OK,
        )

    with (
        patch.object(TraceView, "get_object", return_value=instance),
        patch.object(ModelViewSet, "update", _fake_super_update),
        patch(
            "tracer.views.trace.bounded_list_postgres_reads",
            return_value=nullcontext(),
        ),
        patch(
            "tracer.services.simulation_recordings.trace_header_is_withheld",
            return_value=withheld,
        ),
        patch("tracer.services.simulation_recordings.withhold_trace_headers"),
        patch("tracer.views.trace._serve_trace_rows_without_attachments"),
        patch("tracer.views.trace.mirror_traces_on_commit") as mirror,
    ):
        response = view.update(request, pk=TRACE_ID)

    assert response.status_code == status.HTTP_200_OK
    if withheld:
        assert RECORDING_URL not in str(response.data)
        assert RECORDING_URL not in str(instance.input)
        assert RECORDING_URL not in str(instance.output)
        assert instance.saved_update_fields == [
            ["input", "output", "metadata", "error"]
        ]
        # The ClickHouse copy is written again without the recording.
        mirror.assert_called_once_with([TRACE_ID])
    else:
        assert RECORDING_URL in str(response.data["input"])
        assert RECORDING_URL in str(response.data["output"])
        assert instance.saved_update_fields == []
        mirror.assert_not_called()


@pytest.mark.parametrize("withheld", [True, False])
def test_update_project_move_honours_pre_write_recording_gate(withheld: bool):
    instance = _FakeTraceInstance(
        project_id=PROJECT_A,
        metadata={"call_execution_id": "call-1"},
    )
    view = TraceView()
    request = _make_request("patch", {"project": PROJECT_B})

    def _fake_super_update(_self, _req, *_args, **_kwargs):
        instance.project_id = PROJECT_B
        return Response(
            {
                "id": TRACE_ID,
                "project": PROJECT_B,
                "metadata": dict(instance.metadata),
                "input": dict(instance.input),
                "output": dict(instance.output),
            },
            status=status.HTTP_200_OK,
        )

    with (
        patch.object(TraceView, "get_object", return_value=instance),
        patch.object(ModelViewSet, "update", _fake_super_update),
        patch(
            "tracer.views.trace.bounded_list_postgres_reads",
            return_value=nullcontext(),
        ),
        patch(
            "tracer.services.simulation_recordings.trace_header_is_withheld",
            return_value=withheld,
        ),
        patch("tracer.services.simulation_recordings.withhold_trace_headers"),
        patch("tracer.views.trace._serve_trace_rows_without_attachments"),
    ):
        response = view.update(request, pk=TRACE_ID)

    assert response.status_code == status.HTTP_200_OK
    if withheld:
        assert RECORDING_URL not in str(response.data)
        assert RECORDING_URL not in str(instance.input)
        assert RECORDING_URL not in str(instance.output)
        assert instance.saved_update_fields == [
            ["input", "output", "metadata", "error"]
        ]
    else:
        assert RECORDING_URL in str(response.data["input"])
        assert RECORDING_URL in str(response.data["output"])
        assert instance.saved_update_fields == []


def test_update_fails_closed_with_503_before_writing_when_gate_unavailable():
    instance = _FakeTraceInstance(
        project_id=PROJECT_A,
        metadata={"call_execution_id": "call-1"},
    )
    view = TraceView()
    request = _make_request("patch", {"metadata": {}})
    super_update = MagicMock()

    with (
        patch.object(TraceView, "get_object", return_value=instance),
        patch.object(ModelViewSet, "update", super_update),
        patch(
            "tracer.views.trace.bounded_list_postgres_reads",
            return_value=nullcontext(),
        ),
        patch(
            "tracer.services.simulation_recordings.trace_header_is_withheld",
            side_effect=TraceEvidenceUnavailable("deadline exceeded"),
        ),
    ):
        response = view.update(request, pk=TRACE_ID)

    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    super_update.assert_not_called()
    assert instance.metadata == {"call_execution_id": "call-1"}


def test_create_gates_response_and_fails_closed_on_unavailable():
    view = TraceView()
    request = _make_request(
        "post",
        {"project": PROJECT_A, "metadata": {"call_execution_id": "call-1"}},
    )
    created_payload = {
        "id": TRACE_ID,
        "project": PROJECT_A,
        "metadata": {"call_execution_id": "call-1"},
        "input": {"audio_url": RECORDING_URL},
        "output": {"summary": f"See {RECORDING_URL}"},
    }

    def _fake_withhold(_org, rows, _exec, _memo, *, deadline):
        from tracer.services.simulation_recordings import strict_mode_payload

        for row in rows:
            strict_mode_payload(row)

    with (
        patch.object(
            ModelViewSet,
            "create",
            return_value=Response(
                dict(created_payload), status=status.HTTP_201_CREATED
            ),
        ),
        patch(
            "tracer.views.trace.bounded_list_postgres_reads",
            return_value=nullcontext(),
        ),
        patch(
            "tracer.services.simulation_recordings.withhold_trace_headers",
            side_effect=_fake_withhold,
        ),
        patch("tracer.views.trace._serve_trace_rows_without_attachments"),
    ):
        response = view.create(request)

    assert response.status_code == status.HTTP_201_CREATED
    assert RECORDING_URL not in str(response.data)

    with (
        patch.object(
            ModelViewSet,
            "create",
            return_value=Response(
                dict(created_payload), status=status.HTTP_201_CREATED
            ),
        ),
        patch(
            "tracer.views.trace.bounded_list_postgres_reads",
            return_value=nullcontext(),
        ),
        patch(
            "tracer.services.simulation_recordings.withhold_trace_headers",
            side_effect=TraceEvidenceUnavailable("deadline exceeded"),
        ),
    ):
        unavailable = view.create(request)

    assert unavailable.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
