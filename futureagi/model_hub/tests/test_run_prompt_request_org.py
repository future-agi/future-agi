"""Tests for authenticated request-organization resolution in run_prompt views."""

from types import SimpleNamespace
from unittest.mock import patch

from model_hub.views.run_prompt import (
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
