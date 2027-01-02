"""Unit tests for workspace scope owner checks, writable workspace checks, and stored workspace queries."""

from types import SimpleNamespace

import pytest
from rest_framework.exceptions import PermissionDenied

from accounts.models import Organization, User
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import Workspace, WorkspaceMembership
from model_hub.models.ai_model import AIModel
from model_hub.models.develop_dataset import Column, Dataset
from model_hub.models.kb import KnowledgeBase
from model_hub.models.optimize_dataset import OptimizeDataset
from model_hub.utils.workspace_scope import (
    require_request_workspace,
    scoped_dataset_queryset_for_stored_workspace,
    scoped_optimize_dataset_queryset,
)
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles

pytestmark = pytest.mark.django_db


@pytest.fixture
def scope_fixture():
    org_a = Organization.objects.create(name="Scope Org A")
    org_b = Organization.objects.create(name="Scope Org B")
    ws_a_default = Workspace.no_workspace_objects.create(
        name="Default A", organization=org_a, is_default=True, is_active=True
    )
    ws_a_other = Workspace.no_workspace_objects.create(
        name="Other A", organization=org_a, is_default=False, is_active=True
    )
    ws_a_inactive = Workspace.no_workspace_objects.create(
        name="Inactive A", organization=org_a, is_default=False, is_active=False
    )
    ws_b = Workspace.no_workspace_objects.create(
        name="Default B", organization=org_b, is_default=True, is_active=True
    )
    owner = User.objects.create_user(
        email="scope-owner@example.test",
        name="Scope Owner",
        password="Scope-Owner-123!",
        organization=org_a,
        organization_role=OrganizationRoles.OWNER,
    )
    OrganizationMembership.no_workspace_objects.create(
        user=owner, organization=org_a, role=OrganizationRoles.OWNER, level=Level.OWNER
    )
    WorkspaceMembership.no_workspace_objects.create(
        user=owner,
        workspace=ws_a_default,
        role=OrganizationRoles.WORKSPACE_ADMIN,
        level=Level.WORKSPACE_ADMIN,
    )
    viewer = User.objects.create_user(
        email="scope-viewer@example.test",
        name="Scope Viewer",
        password="Scope-Viewer-123!",
        organization=org_a,
        organization_role=OrganizationRoles.MEMBER,
    )
    OrganizationMembership.no_workspace_objects.create(
        user=viewer,
        organization=org_a,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
    )
    WorkspaceMembership.no_workspace_objects.create(
        user=viewer,
        workspace=ws_a_default,
        role=OrganizationRoles.WORKSPACE_VIEWER,
        level=Level.WORKSPACE_VIEWER,
    )
    return SimpleNamespace(
        org_a=org_a,
        org_b=org_b,
        ws_a_default=ws_a_default,
        ws_a_other=ws_a_other,
        ws_a_inactive=ws_a_inactive,
        ws_b=ws_b,
        owner=owner,
        viewer=viewer,
    )


def test_scoped_optimize_dataset_respects_explicit_owner(scope_fixture):
    s = scope_fixture
    owned_model = AIModel.all_objects.create(
        user_model_id="owned-model",
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        organization=s.org_a,
        workspace=s.ws_a_default,
        deleted=False,
    )
    owned_dataset = Dataset.no_workspace_objects.create(
        name="Owned Dataset",
        organization=s.org_a,
        workspace=s.ws_a_default,
        deleted=False,
    )
    owned_column = Column.no_workspace_objects.create(
        name="input",
        data_type="text",
        source="OTHERS",
        dataset=owned_dataset,
        deleted=False,
    )
    owned_kb = KnowledgeBase.no_workspace_objects.create(
        name="Owned KB",
        chunk_size=512,
        organization=s.org_a,
        workspace=s.ws_a_default,
        deleted=False,
    )

    foreign_org_row = OptimizeDataset.no_workspace_objects.create(
        name="Foreign Org Row",
        optimize_type="RagPromptTemplate",
        environment="Training",
        version="1",
        organization=s.org_b,
        workspace=s.ws_b,
        model=owned_model,
        column=owned_column,
        knowledge_base=owned_kb,
    )
    other_ws_row = OptimizeDataset.no_workspace_objects.create(
        name="Other Workspace Row",
        optimize_type="RagPromptTemplate",
        environment="Training",
        version="1",
        organization=s.org_a,
        workspace=s.ws_a_other,
        model=owned_model,
    )
    unowned_legacy_row = OptimizeDataset.no_workspace_objects.create(
        name="Legacy Unowned Row",
        optimize_type="RagPromptTemplate",
        environment="Training",
        version="1",
        organization=None,
        workspace=None,
        model=owned_model,
    )
    direct_owned_row = OptimizeDataset.no_workspace_objects.create(
        name="Direct Owned Row",
        optimize_type="RagPromptTemplate",
        environment="Training",
        version="1",
        organization=s.org_a,
        workspace=s.ws_a_default,
    )

    req = SimpleNamespace(
        user=s.owner,
        organization=s.org_a,
        workspace=s.ws_a_default,
    )
    visible_ids = set(
        scoped_optimize_dataset_queryset(req).values_list("id", flat=True)
    )
    assert direct_owned_row.id in visible_ids
    assert unowned_legacy_row.id in visible_ids
    assert foreign_org_row.id not in visible_ids
    assert other_ws_row.id not in visible_ids


def test_require_request_workspace_checks_active_and_write_access(scope_fixture):
    s = scope_fixture
    ok_req = SimpleNamespace(
        user=s.owner, organization=s.org_a, workspace=s.ws_a_default
    )
    resolved = require_request_workspace(ok_req)
    assert resolved.id == s.ws_a_default.id

    for bad_req in (
        SimpleNamespace(user=s.owner, organization=s.org_a, workspace=None),
        SimpleNamespace(user=s.owner, organization=s.org_a, workspace=s.ws_a_inactive),
        SimpleNamespace(user=s.owner, organization=s.org_a, workspace=s.ws_b),
        SimpleNamespace(user=s.viewer, organization=s.org_a, workspace=s.ws_a_default),
    ):
        with pytest.raises(PermissionDenied):
            require_request_workspace(bad_req)


def test_scoped_dataset_queryset_for_stored_workspace(scope_fixture):
    s = scope_fixture
    ds_default = Dataset.no_workspace_objects.create(
        name="Default DS", organization=s.org_a, workspace=s.ws_a_default, deleted=False
    )
    ds_null = Dataset.no_workspace_objects.create(
        name="Legacy Null DS", organization=s.org_a, workspace=None, deleted=False
    )
    ds_other_ws = Dataset.no_workspace_objects.create(
        name="Other WS DS", organization=s.org_a, workspace=s.ws_a_other, deleted=False
    )
    ds_other_org = Dataset.no_workspace_objects.create(
        name="Other Org DS", organization=s.org_b, workspace=s.ws_b, deleted=False
    )
    Dataset.no_workspace_objects.create(
        name="Inactive WS DS",
        organization=s.org_a,
        workspace=s.ws_a_inactive,
        deleted=False,
    )

    ids = set(
        scoped_dataset_queryset_for_stored_workspace(s.ws_a_default).values_list(
            "id", flat=True
        )
    )
    assert ids == {ds_default.id, ds_null.id}
    assert ds_other_ws.id not in ids
    assert ds_other_org.id not in ids

    assert list(scoped_dataset_queryset_for_stored_workspace(s.ws_a_inactive)) == []
    assert list(scoped_dataset_queryset_for_stored_workspace(None)) == []
