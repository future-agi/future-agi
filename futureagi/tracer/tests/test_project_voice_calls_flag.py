"""Tests for ``has_voice_calls`` on ``GET /tracer/project/{id}/``."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock, patch

import pytest
from rest_framework import status

from model_hub.models.ai_model import AIModel
from tracer.models.attachment import AttachmentScope
from tracer.models.project import Project, ProjectSourceChoices
from tracer.serializers.project import ProjectDetailResponseSerializer
from tracer.services.read_deadlines import ReadDeadline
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
    # Non-conversation recent root exists -> short-circuit to False on query 1.
    service = MagicMock()
    service.has_root_span.return_value = True
    with (
        patch("tracer.views.project._project_has_traces", return_value=True),
        patch("tracer.views.trace.TraceViewQueryService", return_value=service),
    ):
        response = auth_client.get(
            f"/tracer/project/{project.id}/",
            {"include_has_traces": "true"},
        )

    assert response.status_code == status.HTTP_200_OK
    assert response.json()["result"]["has_voice_calls"] is False
    _assert_recent_root_reads(service, [False])


def _assert_recent_root_reads(service, conversation):
    """One read per value of ``conversation``, each over the last 30 days."""
    reads = service.has_root_span.call_args_list
    assert [read.kwargs["conversation"] for read in reads] == conversation
    for read in reads:
        age = datetime.now(UTC) - read.kwargs["since"]
        assert timedelta(days=30) <= age < timedelta(days=30, minutes=5)


@pytest.mark.parametrize(
    ("answers", "voice_only", "reads"),
    [
        # Pure recent voice project: only conversation roots.
        ([False, True], True, [False, True]),
        # Mixed project: a recent other root short-circuits immediately.
        ([True], False, [False]),
        # Stale-only voice project (no roots within the window).
        ([False, False], False, [False, True]),
    ],
    ids=["voice-only", "mixed", "stale"],
)
def test_has_recent_voice_only_roots_distinguishes_voice_only_mixed_and_stale(
    answers, voice_only, reads
):
    service = MagicMock()
    service.has_root_span.side_effect = answers
    with patch("tracer.views.trace.TraceViewQueryService", return_value=service):
        found = _has_recent_voice_only_roots(
            "proj", read_deadline=ReadDeadline.start(2_000)
        )
    assert found is voice_only
    _assert_recent_root_reads(service, reads)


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
