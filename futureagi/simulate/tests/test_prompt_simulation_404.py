from types import SimpleNamespace
from unittest.mock import patch

from django.http import Http404

from simulate.views import prompt_simulation as ps


def _fake_request(validated_data=None):
    return SimpleNamespace(
        user=SimpleNamespace(id="user-1", organization=SimpleNamespace(id="org-1")),
        organization=SimpleNamespace(id="org-1"),
        validated_data=validated_data or {},
        data=validated_data or {},
    )


def test_create_prompt_simulation_returns_404_when_template_missing():
    view = ps.PromptSimulationListCreateView()
    request = _fake_request(
        {
            "name": "sim",
            "prompt_version_id": "00000000-0000-0000-0000-000000000002",
            "scenario_ids": [],
        }
    )

    with (
        patch.object(ps, "get_request_organization", return_value=request.organization),
        patch.object(ps, "get_object_or_404", side_effect=Http404("Not found")),
    ):
        response = ps.PromptSimulationListCreateView.post.__wrapped__(
            view, request, "00000000-0000-0000-0000-000000000001"
        )

    assert response.status_code == 404


def test_delete_prompt_simulation_returns_404_when_missing():
    view = ps.PromptSimulationDetailView()
    request = _fake_request()

    with (
        patch.object(ps, "get_request_organization", return_value=request.organization),
        patch.object(ps, "get_object_or_404", side_effect=Http404("Not found")),
    ):
        response = view.delete(
            request,
            "00000000-0000-0000-0000-000000000001",
            "00000000-0000-0000-0000-000000000002",
        )

    assert response.status_code == 404


def test_execute_prompt_simulation_returns_404_when_missing():
    view = ps.ExecutePromptSimulationView()
    request = _fake_request({})

    with (
        patch.object(ps, "get_request_organization", return_value=request.organization),
        patch.object(ps, "get_object_or_404", side_effect=Http404("Not found")),
    ):
        response = ps.ExecutePromptSimulationView.post.__wrapped__(
            view,
            request,
            "00000000-0000-0000-0000-000000000001",
            "00000000-0000-0000-0000-000000000002",
        )

    assert response.status_code == 404
