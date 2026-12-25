"""Tests that _live_link ignores links whose Observe project was soft-deleted."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from tracer.models.omega_deployment_link import (
    ObserveLinkKind,
    OmegaDeploymentObserveLink,
)
from tracer.models.project import Project
from tracer.views.omega_run_events import _live_link


@pytest.mark.django_db
def test_live_link_excludes_soft_deleted_project_and_recovers_after_relink():
    org = Organization.objects.create(name="Omega Link Org")
    ws = Workspace.objects.create(name="WS", organization=org, is_default=True)
    proj_old = Project.no_workspace_objects.create(
        name="deploy/alpha",
        organization=org,
        workspace=ws,
        model_type="GenerativeLLM",
        trace_type="observe",
        deleted=False,
    )
    proj_new = Project.no_workspace_objects.create(
        name="deploy/alpha-v2",
        organization=org,
        workspace=ws,
        model_type="GenerativeLLM",
        trace_type="observe",
        deleted=False,
    )
    deployment_id = "dep-0123456789abcdef"
    link = OmegaDeploymentObserveLink.no_workspace_objects.create(
        organization=org,
        workspace=ws,
        kind=ObserveLinkKind.DEPLOYMENT,
        ee_deployment_id=deployment_id,
        project=proj_old,
        deleted=False,
    )
    request = SimpleNamespace(organization=org, workspace=ws)

    # Live project resolves the link.
    assert _live_link(request, deployment_id) == link

    # Soft-deleting the project hides the stale link.
    proj_old.deleted = True
    proj_old.save(update_fields=["deleted"])
    assert _live_link(request, deployment_id) is None

    # Moving the link to a new live project restores resolution.
    link.project = proj_new
    link.save(update_fields=["project"])
    assert _live_link(request, deployment_id) == link
