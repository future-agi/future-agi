"""Tests for authenticated request-organization resolution in eval_runner views."""

from types import SimpleNamespace
from unittest.mock import patch

from model_hub.views.eval_runner import (
    _request_dataset_queryset,
    _request_eval_template_queryset,
    _request_organization,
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


def test_request_dataset_queryset_returns_empty_without_request_org():
    request = SimpleNamespace(
        organization=None,
        user=SimpleNamespace(organization=SimpleNamespace(id="user-org")),
    )
    with patch("model_hub.views.eval_runner.Dataset.objects.none") as mock_none:
        mock_none.return_value = "EMPTY_QS"
        assert _request_dataset_queryset(request) == "EMPTY_QS"
        mock_none.assert_called_once()


def test_request_eval_template_queryset_restricts_to_system_without_request_org():
    request = SimpleNamespace(
        organization=None,
        user=SimpleNamespace(organization=SimpleNamespace(id="user-org")),
    )
    with patch(
        "model_hub.views.eval_runner.EvalTemplate.no_workspace_objects.filter"
    ) as mock_filter:
        mock_filter.return_value = "SYSTEM_ONLY_QS"
        assert _request_eval_template_queryset(request) == "SYSTEM_ONLY_QS"
        mock_filter.assert_called_once_with(deleted=False, owner="system")
