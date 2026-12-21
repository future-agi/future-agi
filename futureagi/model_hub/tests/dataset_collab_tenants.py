"""Two-tenant fixtures shared by the dataset collaboration API tests."""

import uuid

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from conftest import WorkspaceAwareAPIClient
from model_hub.models.choices import (
    DatasetSourceChoices,
    DataTypeChoices,
    SourceChoices,
)
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import (
    clear_workspace_context,
    set_workspace_context,
)


def make_tenant(label):
    """A new organization with its owner, default workspace and one dataset."""
    clear_workspace_context()
    org = Organization.objects.create(name=f"Collab Org {label}")
    set_workspace_context(organization=org)
    user = User.objects.create_user(
        email=f"collab-{label}-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="collab-test-password",
        name=f"Collab {label}",
        organization=org,
        organization_role=OrganizationRoles.OWNER,
    )
    membership, _ = OrganizationMembership.no_workspace_objects.get_or_create(
        user=user,
        organization=org,
        defaults={
            "role": OrganizationRoles.OWNER,
            "level": Level.OWNER,
            "is_active": True,
        },
    )
    workspace = Workspace.objects.create(
        name=f"Collab Workspace {label}",
        organization=org,
        is_default=True,
        is_active=True,
        created_by=user,
    )
    WorkspaceMembership.no_workspace_objects.get_or_create(
        user=user,
        workspace=workspace,
        defaults={
            "role": "workspace_admin",
            "level": Level.OWNER,
            "is_active": True,
            "organization_membership": membership,
        },
    )
    set_workspace_context(workspace=workspace, organization=org, user=user)
    dataset = Dataset.objects.create(
        name=f"collab-{label}-{uuid.uuid4().hex[:6]}",
        organization=org,
        workspace=workspace,
        user=user,
        source=DatasetSourceChoices.BUILD.value,
    )
    column = Column.objects.create(
        name="question",
        data_type=DataTypeChoices.TEXT.value,
        dataset=dataset,
        source=SourceChoices.OTHERS.value,
    )
    rows = [Row.objects.create(dataset=dataset, order=i) for i in range(2)]
    cells = [
        Cell.objects.create(
            dataset=dataset, row=row, column=column, value=f"{label}-value-{i}"
        )
        for i, row in enumerate(rows)
    ]
    clear_workspace_context()
    return {
        "org": org,
        "user": user,
        "workspace": workspace,
        "dataset": dataset,
        "column": column,
        "rows": rows,
        "cells": cells,
    }


def make_client(tenant):
    client = WorkspaceAwareAPIClient()
    client.force_authenticate(user=tenant["user"])
    client.set_workspace(tenant["workspace"])
    return client
