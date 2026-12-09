"""One organization cannot squat another's deployment or agent id.

The live-link uniqueness is per organization, and an ensure that names an organization
other than its workspace's is answered as an unknown id. Both ensure routes are covered,
and the paths that read a link by an EE id (agent unlink and curves) are shown to stay
inside the caller's own organization.
"""

import pytest

from accounts.models.workspace import Workspace
from omega_rollout import products as rollout_products
from omega_rollout import readiness
from omega_rollout.testing import admit_for_tests, declare_released
from tfc.utils.error_codes import get_error_message
from tracer.models.omega_deployment_link import OmegaDeploymentObserveLink
from tracer.models.project import Project
from tracer.tests.omega_agents.conftest import (
    agent_url,
    all_rows,
    new_agent_id,
    unlink,
)
from tracer.tests.omega_deployments.conftest import ensure_url, new_deployment_id

pytestmark = [pytest.mark.integration, pytest.mark.django_db]

SQUATTED_DEPLOYMENT = "dep-0123456789abcdef"
SQUATTED_AGENT = "workforce_agent_0f0f0f0f-0000-4000-8000-0123456789ab"
HEADER = "HTTP_X_FI_EXPECTED_ORGANIZATION_ID"
CURVES_URL = "/tracer/omega/agents/{}/curves/"


@pytest.fixture(autouse=True)
def agent_routes_open(settings, organization):
    declare_released(settings, [readiness.AGENT_OBSERVE, readiness.LEARNING_CURVES])
    admit_for_tests(
        organization,
        products=[rollout_products.DEPLOYMENTS, rollout_products.CONSOLE],
    )


@pytest.fixture
def org_b(other_org):
    """Tenant B: another organization, admitted to Deployments and the Console."""
    organization, _, workspace = other_org
    admit_for_tests(
        organization,
        products=[rollout_products.DEPLOYMENTS, rollout_products.CONSOLE],
    )
    return organization, workspace


def ensure_deployment(client, deployment_id, **headers):
    return client.post(
        ensure_url(deployment_id), {"name": "support-agent"}, format="json", **headers
    )


def ensure_agent_with(client, agent_id, **headers):
    return client.post(
        agent_url(agent_id), {"name": "Support Bot"}, format="json", **headers
    )


def links(organization, **where):
    return OmegaDeploymentObserveLink.no_workspace_objects.filter(
        organization=organization, **where
    )


def all_links():
    return OmegaDeploymentObserveLink._base_manager.count()


KINDS = {
    "deployment": (ensure_deployment, new_deployment_id, "ee_deployment_id"),
    "agent": (ensure_agent_with, new_agent_id, "ee_agent_id"),
}


def test_org_b_ensuring_a_deployment_id_first_does_not_block_org_a(
    auth_client, other_org_client, organization, org_b, workspace
):
    b_org, b_workspace = org_b

    theirs = ensure_deployment(other_org_client, SQUATTED_DEPLOYMENT)
    mine = ensure_deployment(auth_client, SQUATTED_DEPLOYMENT)

    assert theirs.status_code == 200, theirs.data
    assert mine.status_code == 200, mine.data
    assert mine.data["result"]["projectId"] != theirs.data["result"]["projectId"]
    a_link = links(organization).get(ee_deployment_id=SQUATTED_DEPLOYMENT)
    b_link = links(b_org).get(ee_deployment_id=SQUATTED_DEPLOYMENT)
    assert a_link.workspace_id == workspace.id
    assert b_link.workspace_id == b_workspace.id
    assert str(a_link.project_id) == mine.data["result"]["projectId"]
    assert str(b_link.project_id) == theirs.data["result"]["projectId"]
    assert Project.no_workspace_objects.get(id=a_link.project_id).organization_id == (
        organization.id
    )
    assert Project.no_workspace_objects.get(id=b_link.project_id).organization_id == (
        b_org.id
    )
    # Each keeps its own answer on the next call.
    assert ensure_deployment(other_org_client, SQUATTED_DEPLOYMENT).data == theirs.data
    assert ensure_deployment(auth_client, SQUATTED_DEPLOYMENT).data == mine.data


def test_org_b_ensuring_an_agent_id_first_does_not_block_org_a(
    auth_client, other_org_client, organization, org_b, workspace
):
    b_org, b_workspace = org_b

    theirs = ensure_agent_with(other_org_client, SQUATTED_AGENT)
    mine = ensure_agent_with(auth_client, SQUATTED_AGENT)

    assert theirs.status_code == 200, theirs.data
    assert mine.status_code == 200, mine.data
    assert mine.data["result"]["projectId"] != theirs.data["result"]["projectId"]
    a_link = links(organization).get(ee_agent_id=SQUATTED_AGENT)
    b_link = links(b_org).get(ee_agent_id=SQUATTED_AGENT)
    assert a_link.workspace_id == workspace.id
    assert b_link.workspace_id == b_workspace.id
    assert str(a_link.project_id) == mine.data["result"]["projectId"]
    assert str(b_link.project_id) == theirs.data["result"]["projectId"]
    assert ensure_agent_with(other_org_client, SQUATTED_AGENT).data == theirs.data
    assert ensure_agent_with(auth_client, SQUATTED_AGENT).data == mine.data


@pytest.mark.parametrize("kind", list(KINDS))
def test_a_header_naming_another_org_is_404_and_writes_nothing(
    kind, auth_client, organization, org_b
):
    ensure, new_id, field = KINDS[kind]
    b_org, _ = org_b
    unknown = ensure(auth_client, new_id(), **{HEADER: "not-a-uuid"})
    assert unknown.status_code == 404
    projects_before = Project.no_workspace_objects.count()
    links_before = all_links()

    refused = ensure(auth_client, new_id(), **{HEADER: str(b_org.id)})

    assert refused.status_code == 404
    assert refused.data["status"] is False
    assert refused.data["message"] == unknown.data["message"]
    assert refused.data["message"] == get_error_message(
        "OMEGA_DEPLOYMENT_OBSERVE_NOT_FOUND"
        if kind == "deployment"
        else "OMEGA_AGENT_OBSERVE_NOT_FOUND"
    )
    assert Project.no_workspace_objects.count() == projects_before
    assert all_links() == links_before


@pytest.mark.parametrize("kind", list(KINDS))
def test_a_header_naming_another_org_for_an_id_linked_here_is_404_and_changes_nothing(
    kind, auth_client, organization, org_b
):
    ensure, new_id, field = KINDS[kind]
    b_org, _ = org_b
    ee_id = new_id()
    first = ensure(auth_client, ee_id)
    assert first.status_code == 200, first.data
    before = all_rows()

    refused = ensure(auth_client, ee_id, **{HEADER: str(b_org.id)})

    assert refused.status_code == 404
    assert refused.data["status"] is False
    assert refused.data["message"] == get_error_message(
        "OMEGA_DEPLOYMENT_OBSERVE_NOT_FOUND"
        if kind == "deployment"
        else "OMEGA_AGENT_OBSERVE_NOT_FOUND"
    )
    assert first.data["result"]["projectId"] not in str(refused.data)
    # The link, its project and its two monitors: every row, untouched.
    assert all_rows() == before
    link = links(organization, **{field: ee_id}).get()
    assert str(link.project_id) == first.data["result"]["projectId"]
    assert not links(b_org).exists()
    assert ensure(auth_client, ee_id).data == first.data


@pytest.mark.parametrize("kind", list(KINDS))
def test_a_matching_header_or_none_is_served_as_before(kind, auth_client, organization):
    ensure, new_id, field = KINDS[kind]
    with_header = ensure(auth_client, new_id(), **{HEADER: str(organization.id)})
    without = ensure(auth_client, new_id())

    assert with_header.status_code == 200, with_header.data
    assert without.status_code == 200, without.data
    assert links(organization).count() == 2


@pytest.mark.parametrize("kind", list(KINDS))
def test_a_second_ensure_in_one_org_reads_the_one_live_link(
    kind, auth_client, organization
):
    ensure, new_id, field = KINDS[kind]
    ee_id = new_id()

    first = ensure(auth_client, ee_id)
    again = ensure(auth_client, ee_id)

    assert first.status_code == again.status_code == 200
    assert again.data == first.data
    assert links(organization, **{field: ee_id}).count() == 1


@pytest.mark.parametrize("kind", list(KINDS))
def test_the_constraint_refuses_a_second_live_link_for_one_org_and_id(
    kind, auth_client, organization, workspace, user
):
    from django.db import IntegrityError, transaction

    ensure, new_id, field = KINDS[kind]
    ee_id = new_id()
    assert ensure(auth_client, ee_id).status_code == 200
    first = links(organization, **{field: ee_id}).get()
    other_workspace = Workspace.no_workspace_objects.create(
        name="Third Workspace",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )

    with pytest.raises(IntegrityError), transaction.atomic():
        OmegaDeploymentObserveLink.no_workspace_objects.create(
            organization=organization,
            workspace=other_workspace,
            kind=first.kind,
            project=first.project,
            created_by=user,
            **{field: ee_id},
        )


@pytest.mark.parametrize("kind", list(KINDS))
def test_another_workspace_of_the_same_org_still_gets_404(
    kind, auth_client, second_workspace_client, organization, second_workspace
):
    ensure, new_id, field = KINDS[kind]
    ee_id = new_id()
    assert ensure(auth_client, ee_id).status_code == 200

    refused = ensure(second_workspace_client, ee_id)

    assert refused.status_code == 404
    assert links(organization, **{field: ee_id}).count() == 1


def test_org_b_cannot_end_org_as_agent_link(
    auth_client, other_org_client, organization, org_b
):
    b_org, _ = org_b
    assert ensure_agent_with(auth_client, SQUATTED_AGENT).status_code == 200

    ended = unlink(other_org_client, SQUATTED_AGENT)

    assert ended.status_code == 200
    assert ended.data["result"] == {"unlinked": False}
    live = links(organization, ee_agent_id=SQUATTED_AGENT).get()
    assert live.deleted is False
    assert not links(b_org).exists()


def test_each_org_ends_only_its_own_link_for_a_shared_agent_id(
    auth_client, other_org_client, organization, org_b
):
    b_org, _ = org_b
    assert ensure_agent_with(auth_client, SQUATTED_AGENT).status_code == 200
    assert ensure_agent_with(other_org_client, SQUATTED_AGENT).status_code == 200

    ended = unlink(other_org_client, SQUATTED_AGENT)

    assert ended.data["result"] == {"unlinked": True}
    assert links(b_org, ee_agent_id=SQUATTED_AGENT).count() == 0
    assert links(organization, ee_agent_id=SQUATTED_AGENT).count() == 1


def test_org_b_cannot_read_org_as_agent_curves_by_project(
    auth_client, other_org_client, organization, org_b
):
    mine = ensure_agent_with(auth_client, SQUATTED_AGENT).data["result"]["projectId"]

    response = other_org_client.get(
        CURVES_URL.format(SQUATTED_AGENT),
        {
            "project_id": mine,
            "start_date": "2026-01-01",
            "end_date": "2026-01-02",
        },
    )

    assert response.status_code == 404
    assert response.data["result"] == get_error_message(
        "OMEGA_AGENT_CURVES_PROJECT_NOT_FOUND"
    )
