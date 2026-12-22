"""Tests for authenticated request-organization resolution in run_prompt views."""

from types import SimpleNamespace
from unittest.mock import patch

from model_hub.views.run_prompt import (
    AddRunPromptColumnView,
    LiteLLMModelListView,
    LiteLLMModelVoicesView,
    RetrieveRunPromptOptionsView,
    RunPromptForRowsView,
    _request_column_queryset,
    _request_dataset_queryset,
    _request_organization,
    _request_run_prompter_queryset,
)


def test_request_organization_returns_bound_request_org():
    org = SimpleNamespace(id="org-1")
    user_org = SimpleNamespace(id="user-org")
    request = SimpleNamespace(
        organization=org,
        user=SimpleNamespace(organization=user_org),
    )
    assert _request_organization(request) is org


def test_request_organization_does_not_fall_back_to_user_org_when_unset():
    user_org = SimpleNamespace(id="user-org")
    request = SimpleNamespace(user=SimpleNamespace(organization=user_org))
    assert _request_organization(request) is None


def test_request_organization_preserves_explicit_none():
    user_org = SimpleNamespace(id="user-org")
    request = SimpleNamespace(
        organization=None,
        user=SimpleNamespace(organization=user_org),
    )
    assert _request_organization(request) is None


def test_request_organization_reads_authenticated_scope_tuple():
    org = SimpleNamespace(id="org-scoped")
    user_org = SimpleNamespace(id="user-org")
    request = SimpleNamespace(
        _authenticated_request_scope=(org, None),
        user=SimpleNamespace(organization=user_org),
    )
    assert _request_organization(request) is org


def test_queryset_helpers_return_empty_without_request_org():
    request = SimpleNamespace(
        organization=None,
        user=SimpleNamespace(organization=SimpleNamespace(id="user-org")),
    )
    with patch("model_hub.views.run_prompt.Dataset.objects.none", return_value="E1"):
        assert _request_dataset_queryset(request) == "E1"
    with patch("model_hub.views.run_prompt.Column.objects.none", return_value="E2"):
        assert _request_column_queryset(request) == "E2"
    with patch(
        "model_hub.views.run_prompt.RunPrompter.objects.none", return_value="E3"
    ):
        assert _request_run_prompter_queryset(request) == "E3"


def _unbound_request(**extra):
    base = {
        "organization": None,
        "workspace": None,
        "user": SimpleNamespace(
            is_authenticated=True,
            organization=SimpleNamespace(id="user-org"),
        ),
    }
    base.update(extra)
    return SimpleNamespace(**base)


def test_add_run_prompt_column_view_returns_403_without_request_org():
    request = _unbound_request(
        validated_data={
            "dataset_id": "ds-1",
            "name": "col-1",
            "config": {"run_prompt_config": {}},
        }
    )
    fn = getattr(
        AddRunPromptColumnView.post, "__wrapped__", AddRunPromptColumnView.post
    )
    response = fn(AddRunPromptColumnView(), request)
    assert response.status_code == 403


def test_retrieve_run_prompt_options_view_returns_403_without_request_org():
    request = _unbound_request()
    response = RetrieveRunPromptOptionsView().get(request)
    assert response.status_code == 403


def test_litellm_model_list_view_returns_403_without_request_org():
    request = _unbound_request(validated_query_data={})
    fn = getattr(LiteLLMModelListView.get, "__wrapped__", LiteLLMModelListView.get)
    response = fn(LiteLLMModelListView(), request)
    assert response.status_code == 403


def test_litellm_model_voices_view_returns_403_without_request_org():
    request = _unbound_request(query_params={"model": "gpt-4o"})
    response = LiteLLMModelVoicesView().get(request)
    assert response.status_code == 403


def test_run_prompt_for_rows_view_returns_403_without_request_org():
    payload = {"run_prompt_ids": ["rp-1"], "row_ids": ["row-1"]}
    request = _unbound_request(data=payload, validated_data=payload)
    fn = getattr(RunPromptForRowsView.post, "__wrapped__", RunPromptForRowsView.post)
    response = fn(RunPromptForRowsView(), request)
    assert response.status_code == 403
