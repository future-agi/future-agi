"""Chat attachments resolve only within the socket's organization and workspace.

Both lookups used for a chat turn are covered: the file text sent to the model
and the file metadata saved on the message. An upload outside the socket's
scope must look exactly like an id that does not exist.

Attached images are read from storage by object key, never through the
browser-facing URL, and a failed read leaves a visible note instead of
disappearing.
"""

import base64
import uuid
from unittest.mock import MagicMock

import pytest
from asgiref.sync import async_to_sync
from minio.error import MinioException
from urllib3.exceptions import HTTPError as StorageTransportError

from ee.falcon_ai.consumers import FalconAIConsumer
from ee.falcon_ai.models import FalconFile

TEXT_MARKER = "synthetic-attachment-text"
EMPTY_CONTENTS = {"text": "", "images": []}
PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"synthetic-image-body"
# The browser-facing MinIO address of a distributed install; the server
# reaches storage at a different, internal address.
BROWSER_STORAGE_BASE = "http://localhost:9005"


def _consumer(user, organization, workspace):
    consumer = FalconAIConsumer()
    consumer.user = user
    consumer.organization = organization
    consumer.organization_id = str(organization.id)
    consumer.workspace = workspace
    return consumer


def _upload(user, organization, workspace, name="report.csv", **overrides):
    """An upload as the upload endpoint stores it (text unless overridden)."""
    fields = {
        "size": len(TEXT_MARKER),
        "content_type": "text/csv",
        "storage_key": f"falcon-ai/{organization.id}/{uuid.uuid4()}/{name}",
        "storage_url": f"https://storage.invalid/falcon-ai/{organization.id}/{name}",
        "text_content": TEXT_MARKER,
    }
    fields.update(overrides)
    return FalconFile.objects.create(
        organization=organization,
        workspace=workspace,
        user=user,
        name=name,
        **fields,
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


class _FakeObject:
    """A stored object as the storage client returns it."""

    def __init__(self, body, read_error=None):
        self.body = body
        self.read_error = read_error
        self.closed = False
        self.released = False

    def read(self):
        if self.read_error is not None:
            raise self.read_error
        return self.body

    def close(self):
        self.closed = True

    def release_conn(self):
        self.released = True


class _FakeStorage:
    """Serves objects by bucket and key, as the internal storage endpoint does."""

    def __init__(self, objects=None, error=None):
        self.objects = objects or {}
        self.error = error
        self.calls = []

    def get_object(self, bucket_name, object_key):
        self.calls.append((bucket_name, object_key))
        if self.error is not None:
            raise self.error
        # A missing object fails the read.
        return self.objects[(bucket_name, object_key)]


def _image_upload(user, workspace):
    """An image upload whose stored URL names the browser-facing host."""
    from tfc.settings.settings import UPLOAD_BUCKET_NAME

    key = f"falcon-ai/{user.organization.id}/{uuid.uuid4()}/screenshot.png"
    return _upload(
        user,
        user.organization,
        workspace,
        name="screenshot.png",
        size=len(PNG_BYTES),
        content_type="image/png",
        storage_key=key,
        storage_url=f"{BROWSER_STORAGE_BASE}/{UPLOAD_BUCKET_NAME}/{key}",
        text_content="",
    )


def _use_storage(monkeypatch, storage):
    monkeypatch.setattr("tfc.utils.storage_client.get_storage_client", lambda: storage)


def _block_browser_fetch(monkeypatch):
    """The browser-facing URL is not reachable from the server; record attempts."""
    import httpx

    fetches = []

    def unreachable(url, *args, **kwargs):
        fetches.append(url)
        raise httpx.ConnectError("synthetic: browser host unreachable from server")

    monkeypatch.setattr(httpx, "get", unreachable)
    return fetches


@pytest.mark.django_db(transaction=True)
def test_image_is_read_by_key_when_browser_url_is_unreachable(
    user, workspace, monkeypatch
):
    from tfc.settings.settings import UPLOAD_BUCKET_NAME

    image = _image_upload(user, workspace)
    stored = _FakeObject(PNG_BYTES)
    storage = _FakeStorage({(UPLOAD_BUCKET_NAME, image.storage_key): stored})
    _use_storage(monkeypatch, storage)
    browser_fetches = _block_browser_fetch(monkeypatch)

    consumer = _consumer(user, user.organization, workspace)
    contents, metadata = _lookups(consumer, [image.id])

    assert contents["images"] == [
        {
            "type": "image",
            "source": {
                "type": "base64",
                "media_type": "image/png",
                "data": base64.b64encode(PNG_BYTES).decode("ascii"),
            },
        }
    ]
    assert f"[Attached image: {image.name}]" in contents["text"]
    assert "could not be loaded" not in contents["text"]
    assert storage.calls == [(UPLOAD_BUCKET_NAME, image.storage_key)]
    assert browser_fetches == []
    assert stored.closed and stored.released
    # The preview URL saved on the message stays the browser-facing one.
    assert [entry["url"] for entry in metadata] == [image.storage_url]


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "failure, error_type",
    [
        ("transport", "HTTPError"),
        ("denied", "MinioException"),
        ("missing", "KeyError"),
        ("read", "HTTPError"),
    ],
)
def test_unreadable_image_leaves_a_visible_note(
    user, workspace, monkeypatch, failure, error_type
):
    from tfc.settings.settings import UPLOAD_BUCKET_NAME

    error_text = "synthetic-storage-error-detail"
    image = _image_upload(user, workspace)
    stored = None
    if failure == "transport":
        storage = _FakeStorage(error=StorageTransportError(error_text))
    elif failure == "denied":
        storage = _FakeStorage(error=MinioException(error_text))
    elif failure == "missing":
        storage = _FakeStorage()
    else:
        stored = _FakeObject(b"", read_error=StorageTransportError(error_text))
        storage = _FakeStorage({(UPLOAD_BUCKET_NAME, image.storage_key): stored})
    _use_storage(monkeypatch, storage)
    _block_browser_fetch(monkeypatch)
    log = MagicMock()
    monkeypatch.setattr("ee.falcon_ai.consumers.logger", log)

    consumer = _consumer(user, user.organization, workspace)
    contents, metadata = _lookups(consumer, [image.id])

    assert contents["images"] == []
    assert f"[Attachment {image.name} could not be loaded]" in contents["text"]
    assert [entry["id"] for entry in metadata] == [str(image.id)]
    if stored is not None:
        assert stored.closed and stored.released

    log.warning.assert_called_once()
    assert log.warning.call_args.args == ("falcon_attachment_unreadable",)
    assert log.warning.call_args.kwargs == {
        "file_id": str(image.id),
        "error_type": error_type,
    }
    assert error_text not in str(log.warning.call_args)
