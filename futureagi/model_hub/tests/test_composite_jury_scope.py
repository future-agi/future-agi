"""Unit tests for fail-closed request-organization scoping in composite jury views and services."""

from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import pytest
from rest_framework.exceptions import NotFound, ValidationError

from model_hub.models.choices import OwnerChoices
from model_hub.services.jury_binding import prepare_jury_binding
from model_hub.services.jury_versions import require_jury_scope
from model_hub.views.composite_jury import jury_scope


def test_jury_scope_uses_bound_request_organization_and_workspace():
    org = SimpleNamespace(id="org-1")
    workspace = SimpleNamespace(id="ws-1", organization_id="org-1")
    user_org = SimpleNamespace(id="user-org")

    bound = SimpleNamespace(
        organization=org,
        workspace=workspace,
        user=SimpleNamespace(organization=user_org),
    )
    assert jury_scope(bound) == (org, workspace)

    scoped = SimpleNamespace(
        _authenticated_request_scope=(org, workspace),
        user=SimpleNamespace(organization=user_org),
    )
    assert jury_scope(scoped) == (org, workspace)


def test_jury_scope_refuses_unbound_or_explicit_none_request_organization():
    user_org = SimpleNamespace(id="user-org")
    workspace = SimpleNamespace(id="ws-1", organization_id="user-org")

    unbound = SimpleNamespace(
        workspace=workspace,
        user=SimpleNamespace(organization=user_org),
    )
    with pytest.raises(NotFound):
        jury_scope(unbound)

    explicit_none = SimpleNamespace(
        organization=None,
        workspace=workspace,
        user=SimpleNamespace(organization=user_org),
    )
    with pytest.raises(NotFound):
        jury_scope(explicit_none)


def test_jury_scope_refuses_missing_or_cross_org_workspace():
    org = SimpleNamespace(id="org-1")
    other_ws = SimpleNamespace(id="ws-2", organization_id="org-2")

    with pytest.raises(NotFound):
        jury_scope(SimpleNamespace(organization=org, workspace=None))

    with pytest.raises(NotFound):
        jury_scope(SimpleNamespace(organization=org, workspace=other_ws))


def test_require_jury_scope_refuses_none_organization_without_attribute_error():
    workspace = SimpleNamespace(id="ws-1", organization_id="org-1")
    template = SimpleNamespace(
        owner=OwnerChoices.USER.value,
        organization_id="org-1",
        workspace_id="ws-1",
    )

    with pytest.raises(ValidationError):
        require_jury_scope(template, None, workspace)

    org = SimpleNamespace(id="org-1")
    require_jury_scope(template, org, workspace)


def test_prepare_jury_binding_refuses_unbound_request_organization():
    user_org = SimpleNamespace(id="org-1")
    workspace = SimpleNamespace(id="ws-1", organization_id="org-1")
    template_id = uuid4()
    template = SimpleNamespace(
        id=template_id,
        owner=OwnerChoices.USER.value,
        template_type="composite",
        organization_id="org-1",
        workspace_id="ws-1",
        config={},
    )
    metric = SimpleNamespace(
        template_id=template_id,
        template=template,
        config={},
        pinned_version_id=None,
    )
    dataset = SimpleNamespace(id=uuid4())

    for request in (
        SimpleNamespace(
            workspace=workspace,
            user=SimpleNamespace(organization=user_org),
        ),
        SimpleNamespace(
            organization=None,
            workspace=workspace,
            user=SimpleNamespace(organization=user_org),
        ),
    ):
        with (
            patch(
                "model_hub.services.jury_binding.select_composite_version",
                return_value=(SimpleNamespace(id=uuid4()), True),
            ),
            patch(
                "model_hub.services.jury_binding.jury_definition",
                return_value={"seats": []},
            ),
            pytest.raises(ValidationError),
        ):
            prepare_jury_binding(request, dataset, {}, metric=metric)


def test_prepare_jury_binding_does_not_query_user_org_when_request_org_unbound():
    user_org = SimpleNamespace(id="org-1")
    workspace = SimpleNamespace(id="ws-1", organization_id="org-1")
    template_id = uuid4()
    unbound = SimpleNamespace(
        workspace=workspace,
        user=SimpleNamespace(organization=user_org),
    )

    with patch(
        "model_hub.services.jury_binding.EvalTemplate.no_workspace_objects.filter"
    ) as mock_filter:
        mock_filter.return_value.first.return_value = None
        prepare_jury_binding(
            unbound, SimpleNamespace(id=uuid4()), {"template_id": str(template_id)}
        )

    mock_filter.assert_called_once()
    scope_q = mock_filter.call_args.args[0]
    assert ("owner", OwnerChoices.SYSTEM.value) in scope_q.children
    assert all(
        child != ("organization", user_org)
        for child in scope_q.children
        if isinstance(child, tuple)
    )
    assert "organization" not in str(scope_q)
