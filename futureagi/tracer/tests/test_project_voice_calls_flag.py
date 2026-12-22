"""Tests for ``has_voice_calls`` on ``GET /tracer/project/{id}/``."""

from __future__ import annotations

from unittest.mock import patch

import pytest
from rest_framework import status

from model_hub.models.ai_model import AIModel
from tracer.models.project import Project, ProjectSourceChoices
from tracer.serializers.project import ProjectDetailResponseSerializer

pytestmark = pytest.mark.django_db


def _make_project(
    organization,
    workspace,
    name: str,
    *,
    source: str = ProjectSourceChoices.PROTOTYPE.value,
    trace_type: str = "observe",
) -> Project:
    return Project.objects.create(
        name=name,
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type=trace_type,
        source=source,
    )


def test_retrieve_skips_voice_probe_by_default(auth_client, organization, workspace):
    project = _make_project(organization, workspace, "SDK Voice Default")
    with patch("tracer.views.trace._has_voice_conversation_roots") as probe:
        response = auth_client.get(f"/tracer/project/{project.id}/")

    assert response.status_code == status.HTTP_200_OK
    assert "has_voice_calls" not in response.json()["result"]
    probe.assert_not_called()


def test_retrieve_simulator_project_returns_has_voice_calls_without_voice_probe(
    auth_client, organization, workspace
):
    project = _make_project(
        organization,
        workspace,
        "Simulator Voice",
        source=ProjectSourceChoices.SIMULATOR.value,
    )
    with (
        patch("tracer.views.project._project_has_traces", return_value=True),
        patch("tracer.views.trace._has_voice_conversation_roots") as probe,
    ):
        response = auth_client.get(
            f"/tracer/project/{project.id}/",
            {"include_has_traces": "true"},
        )

    assert response.status_code == status.HTTP_200_OK
    payload = response.json()
    assert ProjectDetailResponseSerializer(data=payload).is_valid(), payload
    assert payload["result"]["has_voice_calls"] is True
    probe.assert_not_called()


def test_retrieve_sdk_voice_project_detects_conversation_roots(
    auth_client, organization, workspace
):
    project = _make_project(
        organization,
        workspace,
        "SDK Instrumented Voice",
        source=ProjectSourceChoices.PROTOTYPE.value,
    )
    with (
        patch("tracer.views.project._project_has_traces", return_value=True),
        patch(
            "tracer.views.trace._has_voice_conversation_roots", return_value=True
        ) as probe,
    ):
        response = auth_client.get(
            f"/tracer/project/{project.id}/",
            {"include_has_traces": "true"},
        )

    assert response.status_code == status.HTTP_200_OK
    payload = response.json()
    assert ProjectDetailResponseSerializer(data=payload).is_valid(), payload
    assert payload["result"]["has_voice_calls"] is True
    probe.assert_called_once()


def test_retrieve_empty_sdk_project_skips_voice_probe(
    auth_client, organization, workspace
):
    project = _make_project(
        organization,
        workspace,
        "Empty SDK Project",
        source=ProjectSourceChoices.PROTOTYPE.value,
    )
    with (
        patch("tracer.views.project._project_has_traces", return_value=False),
        patch("tracer.views.trace._has_voice_conversation_roots") as probe,
    ):
        response = auth_client.get(
            f"/tracer/project/{project.id}/",
            {"include_has_traces": "true"},
        )

    assert response.status_code == status.HTTP_200_OK
    assert response.json()["result"]["has_voice_calls"] is False
    probe.assert_not_called()


def test_retrieve_text_project_and_probe_error_fail_open_to_false(
    auth_client, organization, workspace
):
    project = _make_project(
        organization,
        workspace,
        "SDK Text Project",
        source=ProjectSourceChoices.PROTOTYPE.value,
    )
    with (
        patch("tracer.views.project._project_has_traces", return_value=True),
        patch("tracer.views.trace._has_voice_conversation_roots", return_value=False),
    ):
        resp_text = auth_client.get(
            f"/tracer/project/{project.id}/",
            {"include_has_traces": "true"},
        )
    assert resp_text.status_code == status.HTTP_200_OK
    assert resp_text.json()["result"]["has_voice_calls"] is False

    with (
        patch("tracer.views.project._project_has_traces", return_value=True),
        patch(
            "tracer.views.trace._has_voice_conversation_roots",
            side_effect=RuntimeError("clickhouse unavailable"),
        ),
    ):
        resp_err = auth_client.get(
            f"/tracer/project/{project.id}/",
            {"include_has_traces": "true"},
        )
    assert resp_err.status_code == status.HTTP_200_OK
    assert resp_err.json()["result"]["has_voice_calls"] is False
