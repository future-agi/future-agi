"""Tenant and workspace scope primitives (tfc.utils.tenant_scope, workspace_scope).

The primitives carry the compat rules (explicit request.organization=None stays
empty, workspace-scoped reads require a live accessible workspace), and the
opt-in model hook (``tenant_organization_field``) changes nothing for a model
that does not set it.
"""

from types import SimpleNamespace

import pytest
from rest_framework import serializers

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace, WorkspaceMembership
from model_hub.models.ai_model import AIModel
from tfc.middleware.workspace_context import (
    get_current_organization,
    restored_workspace_context,
)
from tfc.utils.base_model import bound_tenant_scope, tenant_organization_field
from tfc.utils.base_viewset import _for_request_tenant
from tfc.utils.tenant_scope import (
    TenantScopedPrimaryKeyRelatedField,
    caller_organization,
    scope_to_caller,
    set_related_queryset,
)
from tfc.utils.workspace_scope import empty_workspace_filter, model_has_workspace_data
from tracer.models.project import Project

pytestmark = pytest.mark.django_db


def _project(name, organization, workspace):
    return Project.no_workspace_objects.create(
        name=name,
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="experiment",
    )


@pytest.fixture
def tenants(user, organization, workspace):
    other_org = Organization.objects.create(name="Other Organization")
    other_workspace = Workspace.no_workspace_objects.create(
        name="Other Workspace",
        organization=other_org,
        is_default=True,
        is_active=True,
        created_by=user,
    )
    return SimpleNamespace(
        user=user,
        org=organization,
        workspace=workspace,
        project=_project("mine", organization, workspace),
        other_org=other_org,
        other_workspace=other_workspace,
        other_project=_project("theirs", other_org, other_workspace),
    )


def _request(tenants, **overrides):
    values = {
        "user": tenants.user,
        "organization": tenants.org,
        "workspace": tenants.workspace,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _ids(queryset):
    return set(queryset.values_list("id", flat=True))


def _all_projects():
    return Project.no_workspace_objects.filter(deleted=False)


def test_scope_to_caller_keeps_only_the_callers_rows(tenants):
    scoped = scope_to_caller(_all_projects(), _request(tenants))
    assert _ids(scoped) == {tenants.project.id}


def test_an_owner_with_a_workspace_reads_only_that_workspace(tenants):
    # No implicit read-all: an organization Owner bound to one workspace does
    # not see another workspace of the same organization.
    second = Workspace.no_workspace_objects.create(
        name="Second Workspace",
        organization=tenants.org,
        is_default=False,
        is_active=True,
        created_by=tenants.user,
    )
    other_project = _project("second", tenants.org, second)
    scoped = scope_to_caller(_all_projects(), _request(tenants))
    assert _ids(scoped) == {tenants.project.id}
    scoped = scope_to_caller(_all_projects(), _request(tenants, workspace=second))
    assert _ids(scoped) == {other_project.id}


def test_a_workspace_of_another_organization_grants_nothing(tenants):
    request = _request(tenants, workspace=tenants.other_workspace)
    assert not scope_to_caller(_all_projects(), request).exists()


def test_no_organization_means_no_rows(tenants):
    anonymous = SimpleNamespace(is_authenticated=False)
    request = _request(tenants, organization=None, user=anonymous)
    assert caller_organization(request) is None
    assert not scope_to_caller(_all_projects(), request).exists()


def test_organization_respects_explicit_none_and_falls_back_when_unset(tenants):
    # Explicit request.organization=None (set by authentication) is never widened.
    explicit_none = _request(tenants, organization=None)
    assert caller_organization(explicit_none) is None
    assert not scope_to_caller(_all_projects(), explicit_none).exists()

    # An unbound request without .organization falls back to active membership.
    unbound = SimpleNamespace(user=tenants.user, workspace=tenants.workspace)
    assert caller_organization(unbound) == tenants.org
    assert _ids(scope_to_caller(_all_projects(), unbound)) == {tenants.project.id}


def test_without_a_workspace_requires_workspace_field_none(tenants):
    request = _request(tenants, workspace=None)
    assert not scope_to_caller(_all_projects(), request).exists()
    assert _ids(scope_to_caller(_all_projects(), request, workspace_field=None)) == {
        tenants.project.id
    }


def test_without_a_workspace_a_marked_request_reads_nothing(tenants):
    request = _request(tenants, workspace=None, no_workspace_access=True)
    assert not scope_to_caller(_all_projects(), request).exists()


def test_organization_level_scope_skips_the_workspace(tenants):
    request = _request(tenants, workspace=tenants.other_workspace)
    scoped = scope_to_caller(_all_projects(), request, workspace_field=None)
    assert _ids(scoped) == {tenants.project.id}


def test_without_a_request_the_bound_organization_is_used(tenants):
    with restored_workspace_context(
        organization=tenants.other_org, workspace=None, no_workspace_access=False
    ):
        assert _ids(scope_to_caller(_all_projects(), workspace_field=None)) == {
            tenants.other_project.id
        }
        assert not scope_to_caller(_all_projects()).exists()
    with restored_workspace_context(
        organization=tenants.org,
        workspace=tenants.workspace,
        user=tenants.user,
        no_workspace_access=False,
    ):
        assert _ids(scope_to_caller(_all_projects())) == {tenants.project.id}
    with restored_workspace_context(organization=None, workspace=None):
        assert not scope_to_caller(_all_projects()).exists()


class _ProjectRefSerializer(serializers.Serializer):
    project = TenantScopedPrimaryKeyRelatedField(
        queryset=Project.no_workspace_objects.all()
    )
    projects = TenantScopedPrimaryKeyRelatedField(
        queryset=Project.no_workspace_objects.all(), many=True, required=False
    )


def test_scoped_related_field_rejects_another_tenants_id(tenants):
    context = {"request": _request(tenants)}
    mine = _ProjectRefSerializer(
        data={"project": str(tenants.project.id)}, context=context
    )
    assert mine.is_valid(), mine.errors
    theirs = _ProjectRefSerializer(
        data={"project": str(tenants.other_project.id)}, context=context
    )
    assert not theirs.is_valid()
    assert theirs.errors["project"][0].code == "does_not_exist"
    many = _ProjectRefSerializer(
        data={
            "project": str(tenants.project.id),
            "projects": [str(tenants.project.id), str(tenants.other_project.id)],
        },
        context=context,
    )
    assert not many.is_valid()
    assert "projects" in many.errors


def test_set_related_queryset_sets_the_child_relation_too():
    field = serializers.PrimaryKeyRelatedField(
        queryset=Project.no_workspace_objects.all(), many=True
    )
    narrowed = Project.no_workspace_objects.none()
    set_related_queryset(field, narrowed)
    assert field.child_relation.queryset is narrowed
    assert field.queryset is narrowed


def test_managers_are_unchanged_for_a_model_that_does_not_opt_in(tenants):
    assert tenant_organization_field(Project) is None
    with restored_workspace_context(
        organization=tenants.other_org, workspace=None, no_workspace_access=False
    ):
        # bound_tenant_scope itself is a no-op when tenant_organization_field is unset,
        # while BaseModelManager still applies organization_scope_q for workspace models.
        assert _ids(bound_tenant_scope(_all_projects(), Project)) == {
            tenants.project.id,
            tenants.other_project.id,
        }
        assert _ids(Project.objects.all()) == {tenants.other_project.id}
    with restored_workspace_context(organization=None, workspace=None):
        assert {tenants.project.id, tenants.other_project.id} <= _ids(
            Project.objects.all()
        )


def test_an_opted_in_model_is_scoped_to_the_bound_organization(tenants, monkeypatch):
    monkeypatch.setattr(
        Project, "tenant_organization_field", "organization", raising=False
    )
    with restored_workspace_context(
        organization=tenants.other_org, workspace=None, no_workspace_access=False
    ):
        assert _ids(Project.objects.all()) == {tenants.other_project.id}
        assert _ids(Project.all_objects.all()) == {tenants.other_project.id}
        # The unscoped manager stays unscoped.
        assert tenants.project.id in _ids(Project.no_workspace_objects.all())
    with restored_workspace_context(organization=None, workspace=None):
        # No bound organization (a management command): unchanged.
        assert {tenants.project.id, tenants.other_project.id} <= _ids(
            Project.objects.all()
        )


def test_viewset_hook_uses_an_opted_in_lookup(tenants):
    class ProjectChild:
        tenant_organization_field = "organization"

    scoped = _for_request_tenant(_all_projects(), ProjectChild, _request(tenants))
    assert _ids(scoped) == {tenants.project.id}

    class NotOptedIn:
        pass

    unscoped = _for_request_tenant(_all_projects(), NotOptedIn, _request(tenants))
    assert _ids(unscoped) == {tenants.project.id, tenants.other_project.id}


def test_empty_workspace_filter_fails_closed_only_for_a_marked_context(tenants):
    with restored_workspace_context(workspace=None, no_workspace_access=True):
        assert not _all_projects().filter(empty_workspace_filter()).exists()
    with restored_workspace_context(workspace=None, no_workspace_access=False):
        assert _all_projects().filter(empty_workspace_filter()).count() == 2


def test_model_has_workspace_data():
    assert model_has_workspace_data(Project) is True
    assert model_has_workspace_data(Organization) is False
    assert model_has_workspace_data(WorkspaceMembership) is False


def test_urlconf_loads_without_an_organization_only_context(tenants, monkeypatch):
    from mcp_server import api_executor

    seen = []
    monkeypatch.setattr(
        api_executor,
        "ensure_urlconf_loaded",
        lambda: seen.append(get_current_organization()),
    )
    with restored_workspace_context(
        organization=tenants.org, workspace=None, no_workspace_access=False
    ):
        api_executor.load_urlconf_outside_workspace()
        assert get_current_organization() == tenants.org
    assert seen == [None]
