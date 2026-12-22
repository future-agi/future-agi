"""Tests for ``has_voice_calls`` on ``GET /tracer/project/{id}/``."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from rest_framework import status

from model_hub.models.ai_model import AIModel
from tracer.models.attachment import AttachmentScope
from tracer.models.project import Project, ProjectSourceChoices
from tracer.serializers.project import ProjectDetailResponseSerializer
from tracer.services.clickhouse.read_budget import ReadDeadline
from tracer.views.trace import _has_recent_voice_only_roots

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
    with patch("tracer.views.trace._has_recent_voice_only_roots") as probe:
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
        patch("tracer.views.trace._has_recent_voice_only_roots") as probe,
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


def test_retrieve_sdk_voice_project_detects_recent_voice_only_roots(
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
            "tracer.views.trace._has_recent_voice_only_roots", return_value=True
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


def test_retrieve_empty_or_unavailable_sdk_project_skips_voice_probe(
    auth_client, organization, workspace
):
    project = _make_project(
        organization,
        workspace,
        "Empty SDK Project",
        source=ProjectSourceChoices.PROTOTYPE.value,
    )
    for has_traces in (False, None):
        with (
            patch("tracer.views.project._project_has_traces", return_value=has_traces),
            patch("tracer.views.trace._has_recent_voice_only_roots") as probe,
        ):
            response = auth_client.get(
                f"/tracer/project/{project.id}/",
                {"include_has_traces": "true"},
            )

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["result"]["has_voice_calls"] is False
        probe.assert_not_called()


def test_retrieve_mixed_text_and_voice_project_keeps_observe_mode(
    auth_client, organization, workspace
):
    project = _make_project(
        organization,
        workspace,
        "Mixed Text And Voice Project",
        source=ProjectSourceChoices.PROTOTYPE.value,
    )
    mock_ch = MagicMock()
    # Non-conversation recent root exists -> short-circuit to False on query 1.
    mock_ch.execute_ch_query.return_value = SimpleNamespace(data=[{"present": 1}])
    with (
        patch("tracer.views.project._project_has_traces", return_value=True),
        patch("tracer.views.trace.V2AnalyticsQueryService", return_value=mock_ch),
    ):
        response = auth_client.get(
            f"/tracer/project/{project.id}/",
            {"include_has_traces": "true"},
        )

    assert response.status_code == status.HTTP_200_OK
    assert response.json()["result"]["has_voice_calls"] is False
    assert mock_ch.execute_ch_query.call_count == 1
    query = mock_ch.execute_ch_query.call_args[0][0]
    assert "INTERVAL 30 DAY" in query
    assert "observation_type != 'conversation'" in query


def test_has_recent_voice_only_roots_distinguishes_voice_only_mixed_and_stale():
    deadline = ReadDeadline.start(2_000)

    # Pure recent voice project: no non-conversation roots, >=1 conversation root.
    mock_voice = MagicMock()
    mock_voice.execute_ch_query.side_effect = [
        SimpleNamespace(data=[]),
        SimpleNamespace(data=[{"present": 1}]),
    ]
    with patch("tracer.views.trace.V2AnalyticsQueryService", return_value=mock_voice):
        assert (
            _has_recent_voice_only_roots("proj-voice", read_deadline=deadline) is True
        )
    assert mock_voice.execute_ch_query.call_count == 2
    assert "INTERVAL 30 DAY" in mock_voice.execute_ch_query.call_args_list[0][0][0]
    assert "INTERVAL 30 DAY" in mock_voice.execute_ch_query.call_args_list[1][0][0]

    # Mixed project: recent non-conversation root short-circuits immediately.
    mock_mixed = MagicMock()
    mock_mixed.execute_ch_query.return_value = SimpleNamespace(data=[{"present": 1}])
    with patch("tracer.views.trace.V2AnalyticsQueryService", return_value=mock_mixed):
        assert (
            _has_recent_voice_only_roots("proj-mixed", read_deadline=deadline) is False
        )
    assert mock_mixed.execute_ch_query.call_count == 1

    # Stale-only voice project (no roots within 30-day window): False.
    mock_stale = MagicMock()
    mock_stale.execute_ch_query.side_effect = [
        SimpleNamespace(data=[]),
        SimpleNamespace(data=[]),
    ]
    with patch("tracer.views.trace.V2AnalyticsQueryService", return_value=mock_stale):
        assert (
            _has_recent_voice_only_roots("proj-stale", read_deadline=deadline) is False
        )
    assert mock_stale.execute_ch_query.call_count == 2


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
        patch("tracer.views.trace._has_recent_voice_only_roots", return_value=False),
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
            "tracer.views.trace._has_recent_voice_only_roots",
            side_effect=RuntimeError("clickhouse unavailable"),
        ),
    ):
        resp_err = auth_client.get(
            f"/tracer/project/{project.id}/",
            {"include_has_traces": "true"},
        )
    assert resp_err.status_code == status.HTTP_200_OK
    assert resp_err.json()["result"]["has_voice_calls"] is False


def test_retrieve_attachment_enabled_observe_project_keeps_trace_grid_mode(
    auth_client, organization, workspace
):
    project = _make_project(
        organization,
        workspace,
        "SDK Voice With Attachments",
        source=ProjectSourceChoices.PROTOTYPE.value,
    )
    scope = AttachmentScope.objects.create(
        organization=organization,
        workspace=workspace,
        project=project,
        enabled=True,
    )
    with (
        patch("tracer.views.project._project_has_traces", return_value=True),
        patch(
            "tracer.views.trace._has_recent_voice_only_roots", return_value=True
        ) as probe,
    ):
        response = auth_client.get(
            f"/tracer/project/{project.id}/",
            {"include_has_traces": "true"},
        )

    assert response.status_code == status.HTTP_200_OK
    assert response.json()["result"]["has_voice_calls"] is False
    probe.assert_not_called()

    # Disabled attachment scope keeps SDK voice-call grid detection active.
    AttachmentScope.objects.filter(pk=scope.pk).update(
        enabled=False,
        policy_version=scope.policy_version + 1,
    )
    with (
        patch("tracer.views.project._project_has_traces", return_value=True),
        patch(
            "tracer.views.trace._has_recent_voice_only_roots", return_value=True
        ) as probe,
    ):
        response_disabled = auth_client.get(
            f"/tracer/project/{project.id}/",
            {"include_has_traces": "true"},
        )

    assert response_disabled.status_code == status.HTTP_200_OK
    assert response_disabled.json()["result"]["has_voice_calls"] is True
    probe.assert_called_once()


def test_retrieve_simulator_project_with_attachments_stays_in_voice_call_mode(
    auth_client, organization, workspace
):
    project = _make_project(
        organization,
        workspace,
        "Simulator With Attachments",
        source=ProjectSourceChoices.SIMULATOR.value,
    )
    AttachmentScope.objects.create(
        organization=organization,
        workspace=workspace,
        project=project,
        enabled=True,
    )
    with (
        patch("tracer.views.project._project_has_traces", return_value=True),
        patch("tracer.views.trace._has_recent_voice_only_roots") as probe,
    ):
        response = auth_client.get(
            f"/tracer/project/{project.id}/",
            {"include_has_traces": "true"},
        )

    assert response.status_code == status.HTTP_200_OK
    assert response.json()["result"]["has_voice_calls"] is True
    probe.assert_not_called()
