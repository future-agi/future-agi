"""Chat attachments resolve only within the socket's organization and workspace.

Both lookups used for a chat turn are covered: the file text sent to the model
and the file metadata saved on the message. An upload outside the socket's
scope must look exactly like an id that does not exist.
"""

import uuid

import pytest
from asgiref.sync import async_to_sync

from ee.falcon_ai.consumers import FalconAIConsumer
from ee.falcon_ai.models import FalconFile

TEXT_MARKER = "synthetic-attachment-text"
EMPTY_CONTENTS = {"text": "", "images": []}


def _consumer(user, organization, workspace):
    consumer = FalconAIConsumer()
    consumer.user = user
    consumer.organization = organization
    consumer.organization_id = str(organization.id)
    consumer.workspace = workspace
    return consumer


def _upload(user, organization, workspace, name="report.csv"):
    """A text upload as the upload endpoint stores it."""
    return FalconFile.objects.create(
        organization=organization,
        workspace=workspace,
        user=user,
        name=name,
        size=len(TEXT_MARKER),
        content_type="text/csv",
        storage_key=f"falcon-ai/{organization.id}/{uuid.uuid4()}/{name}",
        storage_url=f"https://storage.invalid/falcon-ai/{organization.id}/{name}",
        text_content=TEXT_MARKER,
    )


def _lookups(consumer, file_ids):
    """What one chat turn reads for these ids: model content and saved metadata."""
    ids = [str(file_id) for file_id in file_ids]
    contents = async_to_sync(consumer._load_file_contents)(ids)
    metadata = async_to_sync(consumer._get_files_metadata)(ids)
    return contents, metadata


def _other_organization(user, *, membership_active=True):
    """A second organization the same user belongs to, with its own workspace."""
    from accounts.models.organization import Organization
    from accounts.models.organization_membership import OrganizationMembership
    from accounts.models.workspace import Workspace
    from tfc.constants.levels import Level

    suffix = uuid.uuid4().hex[:8]
    other_org = Organization.objects.create(name=f"Synthetic other org {suffix}")
    other_ws = Workspace.objects.create(
        name=f"Synthetic other org WS {suffix}",
        organization=other_org,
        is_default=True,
        is_active=True,
        created_by=user,
    )
    OrganizationMembership.no_workspace_objects.create(
        user=user,
        organization=other_org,
        role="Member",
        level=Level.MEMBER,
        is_active=membership_active,
    )
    return other_org, other_ws


def _other_workspace(user):
    """A second workspace in the user's own organization."""
    from accounts.models.workspace import Workspace

    return Workspace.objects.create(
        name=f"Synthetic other WS {uuid.uuid4().hex[:8]}",
        organization=user.organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )


def _assert_not_attached(consumer, foreign, own=None):
    """The foreign id yields nothing and matches a missing id, alone or mixed."""
    missing = uuid.uuid4()

    contents, metadata = _lookups(consumer, [foreign.id])
    assert contents == EMPTY_CONTENTS
    assert metadata == []
    assert TEXT_MARKER not in str(contents)
    assert foreign.storage_url not in str(metadata)
    assert (contents, metadata) == _lookups(consumer, [missing])

    if own is not None:
        assert _lookups(consumer, [own.id, foreign.id]) == _lookups(
            consumer, [own.id, missing]
        )


@pytest.mark.django_db(transaction=True)
def test_own_upload_in_socket_scope_is_attached(user, workspace):
    own = _upload(user, user.organization, workspace)
    consumer = _consumer(user, user.organization, workspace)

    contents, metadata = _lookups(consumer, [own.id])

    assert TEXT_MARKER in contents["text"]
    assert contents["images"] == []
    assert metadata == [
        {
            "id": str(own.id),
            "name": own.name,
            "size": own.size,
            "content_type": own.content_type,
            "url": own.storage_url,
        }
    ]


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("source_membership_active", [True, False])
def test_upload_from_another_organization_is_not_attached(
    user, workspace, source_membership_active
):
    from accounts.models.organization_membership import OrganizationMembership

    # The user's upload in their first organization.
    foreign = _upload(user, user.organization, workspace)
    other_org, other_ws = _other_organization(user)
    if not source_membership_active:
        # Removed from the organization the file was uploaded in.
        OrganizationMembership.no_workspace_objects.filter(
            user=user, organization=user.organization
        ).update(is_active=False)
    own = _upload(user, other_org, other_ws, name="own.csv")

    # Chat socket in the second organization, with and without a workspace.
    for socket_workspace in (other_ws, None):
        consumer = _consumer(user, other_org, socket_workspace)
        _assert_not_attached(consumer, foreign, own=own)


@pytest.mark.django_db(transaction=True)
def test_upload_from_another_workspace_is_not_attached(user, workspace):
    other_ws = _other_workspace(user)
    foreign = _upload(user, user.organization, other_ws)
    own = _upload(user, user.organization, workspace, name="own.csv")

    consumer = _consumer(user, user.organization, workspace)
    _assert_not_attached(consumer, foreign, own=own)


@pytest.mark.django_db(transaction=True)
def test_socket_without_workspace_attaches_any_workspace_in_its_organization(
    user, workspace
):
    # An organization-wide socket (no workspace) covers every workspace of its
    # own organization, as for conversations.
    other_ws = _other_workspace(user)
    upload = _upload(user, user.organization, other_ws)

    consumer = _consumer(user, user.organization, None)
    contents, metadata = _lookups(consumer, [upload.id])

    assert TEXT_MARKER in contents["text"]
    assert [entry["id"] for entry in metadata] == [str(upload.id)]
