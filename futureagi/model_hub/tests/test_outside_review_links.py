"""Outside review links: who may make one, what opens it, and when it closes."""

import uuid
from datetime import timedelta

import pytest
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from conftest import WorkspaceAwareAPIClient
from model_hub.models.annotation_queues import ReviewInvite
from model_hub.models.dataset_share import WorkspaceSharingPolicy
from model_hub.models.dataset_versions import DatasetVersion, DatasetVersionItem
from model_hub.models.develop_annotations import AnnotationsLabels
from model_hub.models.develop_dataset import Dataset, Row
from model_hub.models.experiments import ExperimentRun, ExperimentRunItem
from tfc.constants.levels import Level
from tfc.middleware.workspace_context import clear_workspace_context

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _clean_context():
    yield
    clear_workspace_context()


@pytest.fixture(autouse=True)
def _links_on(monkeypatch):
    """Making links is off as shipped (test_experiment_review_items.py); the
    rules below hold for a build that turns it on."""
    monkeypatch.setattr(
        "model_hub.views.dataset_result_reviews.OUTSIDE_REVIEW_LINKS", True
    )


@pytest.fixture
def client_of():
    """A client of a user in a workspace."""
    clients = []

    def make(user, workspace):
        client = WorkspaceAwareAPIClient()
        client.force_authenticate(user=user)
        client.set_workspace(workspace)
        clients.append(client)
        return client

    yield make
    for client in clients:
        client.stop_workspace_injection()


@pytest.fixture
def member(workspace, client_of):
    """A client of a workspace member without admin rights."""
    user = User.objects.create_user(
        email=f"member-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="member-test-password",
        name="Member",
        organization=workspace.organization,
    )
    membership, _ = OrganizationMembership.no_workspace_objects.update_or_create(
        user=user,
        organization=workspace.organization,
        defaults={"level": Level.MEMBER, "role": "Member", "is_active": True},
    )
    WorkspaceMembership.no_workspace_objects.update_or_create(
        user=user,
        workspace=workspace,
        defaults={
            "level": Level.WORKSPACE_MEMBER,
            "role": "workspace_member",
            "organization_membership": membership,
            "is_active": True,
        },
    )
    return client_of(user, workspace)


def _policy(workspace, **over):
    return WorkspaceSharingPolicy.objects.update_or_create(
        workspace=workspace,
        defaults={"public_links": True, "max_days": 30, **over},
    )[0]


def _review(client, workspace):
    """The queue id of a one-result review that ``client`` starts."""
    scope = {"organization": workspace.organization, "workspace": workspace}
    dataset = Dataset.no_workspace_objects.create(name="Golden set", **scope)
    row = Row.no_workspace_objects.create(dataset=dataset, order=0)
    version = DatasetVersion.no_workspace_objects.create(dataset=dataset)
    example = DatasetVersionItem.no_workspace_objects.create(
        dataset_version=version, legacy_row=row, input={"question": "2 + 2"}
    )
    run = ExperimentRun.no_workspace_objects.create(
        dataset_version=version, status="completed"
    )
    ExperimentRunItem.no_workspace_objects.create(
        run=run, example_id=example.example_id, status="completed", output="four"
    )
    label = AnnotationsLabels.no_workspace_objects.create(
        name="Comment", type="text", **scope
    )
    response = client.post(
        f"/model-hub/datasets/{dataset.pk}/result-reviews/",
        {
            "mode": "rubric",
            "run_id": str(run.pk),
            "example_ids": [str(example.example_id)],
            "label_ids": [str(label.pk)],
            "name": "Outside review",
        },
        format="json",
    )
    assert response.status_code == 201, response.data
    return response.data["result"]["queue_id"]


def _invites(queue_id):
    return f"/model-hub/annotation-queues/{queue_id}/invites/"


def _invite(client, queue_id, days=7):
    return client.post(
        _invites(queue_id),
        {
            "emails": ["reviewer@example.com"],
            "sample": {"mode": "all"},
            "expires_in_days": days,
        },
        format="json",
    )


def _made(client, queue_id, days=7):
    response = _invite(client, queue_id, days)
    assert response.status_code == 201, response.data
    (invite,) = response.data["result"]["invites"]
    return invite


def _open(invite, item=None):
    token = invite["url_path"].removeprefix("/review/")
    suffix = f"items/{item}/" if item else ""
    return APIClient().get(f"/model-hub/review-links/{token}/{suffix}")


def _answer(invite, item):
    token = invite["url_path"].removeprefix("/review/")
    return APIClient().post(
        f"/model-hub/review-links/{token}/items/{item}/",
        {"values": [{"label_id": str(uuid.uuid4()), "value": {"text": "fine"}}]},
        format="json",
    )


def test_a_member_shares_the_review_they_manage_while_public_links_are_on(
    member, workspace
):
    _policy(workspace)
    queue_id = _review(member, workspace)
    assert member.get(_invites(queue_id)).data["result"]["can_invite"] is True

    invite = _made(member, queue_id)
    page = _open(invite)

    assert page.status_code == 200, page.data
    (item,) = page.data["result"]["item_ids"]
    shown = _open(invite, item)
    assert shown.status_code == 200, shown.data
    assert shown.data["result"]["content"]["output"] == "four"


@pytest.mark.parametrize("stored", [True, False], ids=["switched-off", "never-set"])
def test_no_link_is_made_while_public_links_are_off(auth_client, workspace, stored):
    if stored:
        _policy(workspace, public_links=False)
    queue_id = _review(auth_client, workspace)
    # A rename changes display_name only.
    Workspace.no_workspace_objects.filter(pk=workspace.pk).update(
        display_name="Renamed"
    )

    refused = _invite(auth_client, queue_id)

    assert refused.status_code == 403
    assert refused.json()["result"] == "Public links are off for Renamed."
    assert not ReviewInvite.objects.exists()
    listed = auth_client.get(_invites(queue_id))
    assert listed.status_code == 200
    assert listed.data["result"]["can_invite"] is False


def test_turning_public_links_off_closes_a_link_and_on_reopens_it(
    auth_client, workspace
):
    _policy(workspace)
    invite = _made(auth_client, _review(auth_client, workspace))
    (item,) = _open(invite).data["result"]["item_ids"]

    _policy(workspace, public_links=False)

    for response in (_open(invite), _open(invite, item), _answer(invite, item)):
        assert response.status_code == 403
        assert response.json()["result"].startswith("Public links are turned off")
        assert "four" not in response.content.decode()
        assert workspace.name not in response.content.decode()

    _policy(workspace)
    assert _open(invite).status_code == 200


def test_a_link_is_revoked_while_public_links_are_off(auth_client, workspace):
    _policy(workspace)
    queue_id = _review(auth_client, workspace)
    invite = _made(auth_client, queue_id)
    _policy(workspace, public_links=False)

    response = auth_client.delete(f"{_invites(queue_id)}{invite['id']}/")

    assert response.status_code == 200, response.data
    _policy(workspace)
    assert _open(invite).status_code == 410


def test_a_link_lasts_no_longer_than_the_workspace_allows(auth_client, workspace):
    _policy(workspace, max_days=3)
    queue_id = _review(auth_client, workspace)
    assert auth_client.get(_invites(queue_id)).data["result"]["policy"][
        "expiry_days"
    ] == [1, 3]
    refused = _invite(auth_client, queue_id, days=7)
    assert refused.status_code == 400
    assert refused.json()["result"] == "Public links last at most 3 days here."

    # Lowering the longest time closes a link made before.
    _policy(workspace)
    invite = _made(auth_client, queue_id, days=7)
    ReviewInvite.objects.filter(pk=invite["id"]).update(
        created_at=timezone.now() - timedelta(days=4)
    )
    assert _open(invite).status_code == 200
    _policy(workspace, max_days=3)
    assert _open(invite).status_code == 410
    (listed,) = auth_client.get(_invites(queue_id)).data["result"]["invites"]
    assert listed["status"] == "expired"


def test_a_link_ends_with_its_workspace(auth_client, client_of, workspace, user):
    second = Workspace.no_workspace_objects.create(
        name="Second", organization=workspace.organization, created_by=user
    )
    _policy(second)
    client = client_of(user, second)
    invite = _made(client, _review(client, second))
    (item,) = _open(invite).data["result"]["item_ids"]

    deleted = auth_client.delete(f"/accounts/workspaces/{second.pk}/")
    assert deleted.status_code == 200, deleted.data

    for response in (_open(invite), _open(invite, item), _answer(invite, item)):
        assert response.status_code == 404
        assert response.json()["result"] == "Link not found"
