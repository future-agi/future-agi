"""Dataset sharing and workspace tags refuse changes from support sessions."""

from unittest.mock import patch

import pytest
from rest_framework import status

from accounts.authentication import bearer_is_support_session
from accounts.models.audit_log import AuditAction, AuditLog
from accounts.permissions import RefusesSupportSession
from accounts.services.sos_service import start_sos_session
from accounts.tests.test_rbac_regressions import _make_workspace_user
from model_hub.models.dataset_share import DatasetAccessRecord, WorkspaceSharingPolicy
from model_hub.models.develop_dataset import Dataset
from model_hub.models.experiments import ExperimentsTable
from model_hub.models.workspace_tags import ExperimentTag, WorkspaceTag
from model_hub.services import dataset_share as sharing
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.tests.sign_in import SignedInClient, sign_in

pytestmark = [pytest.mark.django_db, pytest.mark.api]

TAGS_URL = "/model-hub/tags/"

every_tag_write = pytest.mark.parametrize(
    "write", ["create", "rename", "delete", "reassign"]
)


@pytest.fixture
def member(organization, workspace):
    return _make_workspace_user(
        organization,
        workspace,
        org_role=OrganizationRoles.MEMBER,
        org_level=Level.MEMBER,
        ws_role=OrganizationRoles.WORKSPACE_MEMBER,
        ws_level=Level.WORKSPACE_MEMBER,
        prefix="sharing-and-tags-member",
    )


@pytest.fixture
def dataset(organization, workspace, user):
    return Dataset.no_workspace_objects.create(
        name="Shared examples",
        organization=organization,
        workspace=workspace,
        user=user,
        column_order=[],
        column_config={},
    )


@pytest.fixture
def experiment(dataset, user):
    return ExperimentsTable.no_workspace_objects.create(
        name="Tagged experiment", dataset=dataset, user=user, status="Completed"
    )


@pytest.fixture
def linked_tag(organization, workspace, user, experiment):
    """A tag the experiment carries."""
    tag = _tag(organization, workspace, user, "candidate")
    ExperimentTag.objects.create(experiment=experiment, tag=tag)
    return tag


@pytest.fixture
def spare_tag(organization, workspace, user):
    """A tag no experiment carries."""
    return _tag(organization, workspace, user, "golden")


def _tag(organization, workspace, user, name):
    return WorkspaceTag.objects.create(
        organization=organization,
        workspace=workspace,
        name=name,
        name_key=name,
        color="blue",
        created_by=user,
    )


def _support_client(user, workspace):
    access = start_sos_session(user, source="test")["access"]
    assert bearer_is_support_session(user, access) is True
    client = SignedInClient()
    client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {access}",
        HTTP_X_ORGANIZATION_ID=str(workspace.organization_id),
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )
    return client


def _access_url(dataset):
    return f"/model-hub/datasets/{dataset.pk}/access/"


def _policy_url(workspace):
    return f"/model-hub/workspaces/{workspace.pk}/sharing-policy/"


def _tag_url(tag):
    return f"{TAGS_URL}{tag.pk}/"


def _experiment_tags_url(experiment):
    return f"/model-hub/experiments/v2/{experiment.pk}/tags/"


def _grant(person, level):
    return {"grants": [{"user_id": str(person.pk), "level": level}]}


def _write_tags(client, write, linked_tag, spare_tag, experiment):
    if write == "create":
        return client.post(TAGS_URL, {"name": "release"}, format="json")
    if write == "rename":
        return client.patch(_tag_url(linked_tag), {"name": "renamed"}, format="json")
    if write == "delete":
        return client.delete(_tag_url(linked_tag))
    return client.put(
        _experiment_tags_url(experiment),
        {"tag_ids": [str(spare_tag.pk)]},
        format="json",
    )


def _sharing_state():
    """Every stored grant, request, policy and sharing audit entry."""
    audited = AuditLog.no_workspace_objects.filter(
        action__in=[
            AuditAction.DATASET_ACCESS_CHANGED,
            AuditAction.WORKSPACE_SHARING_POLICY_CHANGED,
        ]
    )
    return (
        list(DatasetAccessRecord.objects.order_by("pk").values()),
        list(WorkspaceSharingPolicy.objects.order_by("pk").values()),
        audited.count(),
    )


def _tag_state():
    """Every stored tag and every tag an experiment carries."""
    return (
        list(WorkspaceTag.objects.order_by("pk").values()),
        list(ExperimentTag.objects.order_by("pk").values()),
    )


def _tag_names():
    return set(WorkspaceTag.objects.values_list("name", flat=True))


def _linked_tag_ids(experiment):
    links = ExperimentTag.objects.filter(experiment=experiment)
    return list(links.values_list("tag_id", flat=True))


def _assert_support_refused(response):
    assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
    body = response.json()
    assert body["code"] == "support_session"
    assert body["detail"] == RefusesSupportSession.message


# --- Dataset access and the sharing policy ----------------------------------


@pytest.mark.parametrize("level", ["manage", None], ids=["grant", "remove"])
def test_support_session_cannot_change_dataset_grants(
    user, member, workspace, dataset, level
):
    client = sign_in(user, workspace=workspace)
    saved = client.put(_access_url(dataset), _grant(member, "view"), format="json")
    assert saved.status_code == status.HTTP_200_OK, saved.content
    state = _sharing_state()
    support = _support_client(user, workspace)

    with patch.object(
        sharing, "update_access", wraps=sharing.update_access
    ) as update_access:
        response = support.put(
            _access_url(dataset), _grant(member, level), format="json"
        )

    _assert_support_refused(response)
    update_access.assert_not_called()
    assert _sharing_state() == state


def test_support_session_cannot_set_the_workspace_level(user, workspace, dataset):
    support = _support_client(user, workspace)

    response = support.put(
        _access_url(dataset), {"workspace_level": "none"}, format="json"
    )

    _assert_support_refused(response)
    assert _sharing_state() == ([], [], 0)


@pytest.mark.parametrize(
    "body",
    [{"public_links": True}, {"max_days": 30}],
    ids=["public-links", "retention"],
)
def test_support_session_cannot_change_the_sharing_policy(user, workspace, body):
    WorkspaceSharingPolicy.objects.create(workspace=workspace, max_days=7)
    state = _sharing_state()
    support = _support_client(user, workspace)

    with patch.object(
        sharing, "update_policy", wraps=sharing.update_policy
    ) as update_policy:
        response = support.put(_policy_url(workspace), body, format="json")

    _assert_support_refused(response)
    update_policy.assert_not_called()
    assert _sharing_state() == state


def test_support_session_can_read_access_and_policy(user, workspace, dataset):
    support = _support_client(user, workspace)

    access = support.get(_access_url(dataset))
    policy = support.get(_policy_url(workspace))

    assert access.status_code == status.HTTP_200_OK, access.content
    assert access.json()["dataset_id"] == str(dataset.pk)
    assert policy.status_code == status.HTTP_200_OK, policy.content
    assert policy.json()["workspace_id"] == str(workspace.pk)


def test_signed_in_admin_can_change_grants_and_policy(user, member, workspace, dataset):
    client = sign_in(user, workspace=workspace)

    access = client.put(_access_url(dataset), _grant(member, "edit"), format="json")
    policy = client.put(_policy_url(workspace), {"public_links": True}, format="json")

    assert access.status_code == status.HTTP_200_OK, access.content
    grants = DatasetAccessRecord.objects.get(dataset=dataset).grants
    assert [(g["user_id"], g["level"]) for g in grants] == [(str(member.pk), "edit")]
    assert policy.status_code == status.HTTP_200_OK, policy.content
    assert WorkspaceSharingPolicy.objects.get(workspace=workspace).public_links is True


def test_signed_in_member_keeps_the_role_refusals(user, member, workspace, dataset):
    client = sign_in(member, workspace=workspace)

    access = client.put(_access_url(dataset), _grant(member, "manage"), format="json")
    policy = client.put(_policy_url(workspace), {"public_links": True}, format="json")

    for response in (access, policy):
        assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
        assert response.json()["code"] == "permission_denied"
    assert _sharing_state() == ([], [], 0)


# --- Workspace tags ---------------------------------------------------------


@every_tag_write
def test_support_session_cannot_change_tags(
    user, workspace, experiment, linked_tag, spare_tag, write
):
    state = _tag_state()
    support = _support_client(user, workspace)

    response = _write_tags(support, write, linked_tag, spare_tag, experiment)

    _assert_support_refused(response)
    assert _tag_state() == state


def test_support_session_can_read_tags(user, workspace, experiment, linked_tag):
    support = _support_client(user, workspace)

    response = support.get(TAGS_URL, {"include": "experiments"})

    assert response.status_code == status.HTTP_200_OK, response.content
    result = response.json()["result"]
    assert [tag["id"] for tag in result["results"]] == [str(linked_tag.pk)]
    assert result["experiments"] == {str(experiment.pk): [str(linked_tag.pk)]}


@every_tag_write
@pytest.mark.parametrize("role", ["owner", "member"])
def test_signed_in_writer_can_change_tags(
    user, member, workspace, experiment, linked_tag, spare_tag, role, write
):
    writer = user if role == "owner" else member
    client = sign_in(writer, workspace=workspace)

    response = _write_tags(client, write, linked_tag, spare_tag, experiment)

    assert response.status_code == status.HTTP_200_OK, response.content
    expected_names = {
        "create": {"candidate", "golden", "release"},
        "rename": {"renamed", "golden"},
        "delete": {"golden"},
        "reassign": {"candidate", "golden"},
    }
    expected_links = {"delete": [], "reassign": [spare_tag.pk]}
    assert _tag_names() == expected_names[write]
    assert _linked_tag_ids(experiment) == expected_links.get(write, [linked_tag.pk])
