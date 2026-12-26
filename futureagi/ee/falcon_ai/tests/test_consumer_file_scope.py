"""Chat attachments resolve only within the socket's organization and workspace.

Both lookups used for a chat turn are covered: the file text sent to the model
and the file metadata saved on the message. An upload outside the socket's
scope must look exactly like an id that does not exist.

Attached images are read from storage by object key, never through the
browser-facing URL, and a failed read leaves a visible note instead of
disappearing.

Image reads run a few at a time off the database executor, within per-message
count and byte caps and a deadline, and the frame's id list is checked first.
"""

import asyncio
import base64
import threading
import time
import uuid
from unittest.mock import AsyncMock, MagicMock

import pytest
from asgiref.sync import async_to_sync
from channels.db import database_sync_to_async
from minio.error import MinioException
from urllib3.exceptions import HTTPError as StorageTransportError

from ee.falcon_ai import consumers as falcon_consumers
from ee.falcon_ai.consumers import FalconAIConsumer
from ee.falcon_ai.models import FalconFile
from tfc.utils.private_storage import (
    resolve_private_bucket as _real_resolve_private_bucket,
)

TEXT_MARKER = "synthetic-attachment-text"
EMPTY_CONTENTS = {"text": "", "images": []}
PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"synthetic-image-body"
# The browser-facing MinIO address of a distributed install; the server
# reaches storage at a different, internal address.
BROWSER_STORAGE_BASE = "http://localhost:9005"


@pytest.fixture(autouse=True)
def _attachments_in_one_bucket(monkeypatch):
    """Most tests here serve attachments from one bucket: the private bucket
    resolves to the upload bucket, as on an install without a separate private
    bucket. The two-bucket read is covered on its own below."""
    from tfc.settings.settings import UPLOAD_BUCKET_NAME

    monkeypatch.setattr(
        "tfc.utils.private_storage.resolve_private_bucket",
        lambda **_: UPLOAD_BUCKET_NAME,
    )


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
            "url": f"/falcon-ai/files/{own.id}/",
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
        self.served = 0
        self.closed = False
        self.released = False
        self.done = threading.Event()

    def read(self, amt=None):
        if self.read_error is not None:
            raise self.read_error
        if amt is None:
            amt = len(self.body) - self.served
        chunk = self.body[self.served : self.served + amt]
        self.served += len(chunk)
        return chunk

    def close(self):
        self.closed = True

    def release_conn(self):
        self.released = True
        self.done.set()


class _FakeStorage:
    """Serves objects by bucket and key, as the internal storage endpoint does.

    ``before_read`` runs in the reading thread before an object is returned.
    """

    def __init__(self, objects=None, error=None, before_read=None):
        self.objects = objects or {}
        self.error = error
        self.before_read = before_read
        self.calls = []
        self._lock = threading.Lock()

    def get_object(self, bucket_name, object_key):
        with self._lock:
            self.calls.append((bucket_name, object_key))
        if self.before_read is not None:
            self.before_read(object_key)
        if self.error is not None:
            raise self.error
        # A missing object fails the read.
        return self.objects[(bucket_name, object_key)]


def _image_upload(user, workspace, name="screenshot.png"):
    """An image upload whose stored URL names the browser-facing host."""
    from tfc.settings.settings import UPLOAD_BUCKET_NAME

    key = f"falcon-ai/{user.organization.id}/{uuid.uuid4()}/{name}"
    return _upload(
        user,
        user.organization,
        workspace,
        name=name,
        size=len(PNG_BYTES),
        content_type="image/png",
        storage_key=key,
        storage_url=f"{BROWSER_STORAGE_BASE}/{UPLOAD_BUCKET_NAME}/{key}",
        text_content="",
    )


def _use_storage(monkeypatch, storage):
    monkeypatch.setattr(
        "ee.falcon_ai.consumers._get_attachment_storage_client", lambda: storage
    )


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
    assert [entry["url"] for entry in metadata] == [f"/falcon-ai/files/{image.id}/"]


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "failure, error_type",
    [
        ("transport", "HTTPError"),
        ("denied", "MinioException"),
        ("missing", "KeyError"),
        ("read", "HTTPError"),
        ("oversize", "AttachmentTooLarge"),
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
    elif failure == "read":
        stored = _FakeObject(b"", read_error=StorageTransportError(error_text))
        storage = _FakeStorage({(UPLOAD_BUCKET_NAME, image.storage_key): stored})
    else:
        # The stored object is far larger than its recorded upload size.
        stored = _FakeObject(PNG_BYTES * 100_000)
        storage = _FakeStorage({(UPLOAD_BUCKET_NAME, image.storage_key): stored})
    _use_storage(monkeypatch, storage)
    _block_browser_fetch(monkeypatch)
    log = MagicMock()
    monkeypatch.setattr("ee.falcon_ai.consumers.logger", log)

    consumer = _consumer(user, user.organization, workspace)
    contents, metadata = _lookups(consumer, [image.id])

    assert contents["images"] == []
    assert f"[Attachment {image.name} could not be loaded]" in contents["text"]
    assert contents.get("file_notices") == {str(image.id): {"load_error": True}}
    saved_metadata = consumer._apply_file_notices(metadata, contents["file_notices"])
    assert saved_metadata[0]["id"] == str(image.id)
    assert saved_metadata[0]["load_error"] is True
    assert "skipped" not in saved_metadata[0]
    if stored is not None:
        assert stored.closed and stored.released
        # No more than the recorded size, plus one byte, is read.
        assert stored.served <= image.size + 1

    log.warning.assert_called_once()
    assert log.warning.call_args.args == ("falcon_attachment_unreadable",)
    assert log.warning.call_args.kwargs == {
        "file_id": str(image.id),
        "error_type": error_type,
    }
    assert error_text not in str(log.warning.call_args)


def _stored_images(user, workspace, count):
    """Image uploads and the storage objects that serve each of them."""
    from tfc.settings.settings import UPLOAD_BUCKET_NAME

    images = [
        _image_upload(user, workspace, name=f"screenshot-{index}.png")
        for index in range(count)
    ]
    objects = {
        (UPLOAD_BUCKET_NAME, image.storage_key): _FakeObject(PNG_BYTES)
        for image in images
    }
    return images, objects


def _load(consumer, images):
    return async_to_sync(consumer._load_file_contents)(
        [str(image.id) for image in images]
    )


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "read_timeout, load_deadline",
    [(0.2, 10), (10, 1)],
    ids=["read-timeout", "load-deadline"],
)
def test_slow_image_read_is_abandoned_with_a_note(
    user, workspace, monkeypatch, read_timeout, load_deadline
):
    from tfc.settings.settings import UPLOAD_BUCKET_NAME

    monkeypatch.setattr(
        "ee.falcon_ai.consumers.ATTACHMENT_READ_TIMEOUT_SECONDS", read_timeout
    )
    monkeypatch.setattr(
        "ee.falcon_ai.consumers.ATTACHMENT_LOAD_DEADLINE_SECONDS", load_deadline
    )
    (slow, fast), objects = _stored_images(user, workspace, 2)
    release = threading.Event()

    def before_read(object_key):
        if object_key == slow.storage_key:
            # Held for up to 5 s, past the deadline under test, until released.
            release.wait(5)

    _use_storage(monkeypatch, _FakeStorage(objects, before_read=before_read))
    _block_browser_fetch(monkeypatch)
    log = MagicMock()
    monkeypatch.setattr("ee.falcon_ai.consumers.logger", log)

    consumer = _consumer(user, user.organization, workspace)
    began = time.monotonic()
    try:
        contents = _load(consumer, [slow, fast])
        elapsed = time.monotonic() - began
    finally:
        release.set()

    # Well under the 5 s the slow read is held for.
    assert elapsed < 3
    assert f"[Attachment {slow.name} could not be loaded]" in contents["text"]
    assert f"[Attached image: {fast.name}]" in contents["text"]
    assert len(contents["images"]) == 1
    log.warning.assert_called_once_with(
        "falcon_attachment_unreadable",
        file_id=str(slow.id),
        error_type="TimeoutError",
    )

    # The abandoned read finishes in the background and closes its response;
    # its result is not used.
    late = objects[(UPLOAD_BUCKET_NAME, slow.storage_key)]
    assert late.done.wait(5)
    assert late.closed and late.released
    assert len(contents["images"]) == 1


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("cap", ["count", "bytes"])
def test_images_over_the_message_caps_are_skipped_with_a_note(
    user, workspace, monkeypatch, cap
):
    from tfc.settings.settings import UPLOAD_BUCKET_NAME

    if cap == "count":
        monkeypatch.setattr("ee.falcon_ai.consumers.MAX_IMAGES_PER_MESSAGE", 2)
    else:
        monkeypatch.setattr(
            "ee.falcon_ai.consumers.MAX_IMAGE_BYTES_PER_MESSAGE", 2 * len(PNG_BYTES)
        )
    images, objects = _stored_images(user, workspace, 3)
    storage = _FakeStorage(objects)
    _use_storage(monkeypatch, storage)
    _block_browser_fetch(monkeypatch)

    consumer = _consumer(user, user.organization, workspace)
    contents = _load(consumer, images)

    assert len(contents["images"]) == 2
    skipped = [
        image
        for image in images
        if f"[Attachment {image.name} skipped:" in contents["text"]
    ]
    assert len(skipped) == 1
    assert contents.get("file_notices") == {str(skipped[0].id): {"skipped": True}}
    metadata = async_to_sync(consumer._get_files_metadata)([str(i.id) for i in images])
    saved_metadata = consumer._apply_file_notices(metadata, contents["file_notices"])
    by_id = {entry["id"]: entry for entry in saved_metadata}
    assert by_id[str(skipped[0].id)]["skipped"] is True
    for loaded in images:
        if loaded.id != skipped[0].id:
            assert "skipped" not in by_id[str(loaded.id)]
    # The skipped image is never read from storage.
    assert len(storage.calls) == 2
    assert (UPLOAD_BUCKET_NAME, skipped[0].storage_key) not in storage.calls


@pytest.mark.django_db(transaction=True)
def test_image_reads_run_concurrently(user, workspace, monkeypatch):
    per_socket_cap = getattr(
        falcon_consumers, "MAX_CONCURRENT_ATTACHMENT_READS_PER_SOCKET", 2
    )
    images, objects = _stored_images(user, workspace, per_socket_cap)
    # Every read up to the per-socket cap waits until all are in flight at once.
    in_flight = threading.Barrier(len(images), timeout=5)
    _use_storage(
        monkeypatch, _FakeStorage(objects, before_read=lambda key: in_flight.wait())
    )
    _block_browser_fetch(monkeypatch)

    consumer = _consumer(user, user.organization, workspace)
    contents = _load(consumer, images)

    assert len(contents["images"]) == len(images)
    assert "could not be loaded" not in contents["text"]


def test_attachment_reads_use_their_own_short_limit_storage_client(monkeypatch):
    from tfc.utils import storage_client

    built = []

    class RecordingMinio:
        def __init__(self, endpoint, **kwargs):
            self.endpoint = endpoint
            self.kwargs = kwargs
            built.append(self)

    monkeypatch.setattr(storage_client, "Minio", RecordingMinio)
    monkeypatch.setattr(storage_client, "STORAGE_BACKEND", "minio")
    monkeypatch.setattr(storage_client, "_client", None)
    monkeypatch.setattr(falcon_consumers, "_attachment_storage_client", None)
    monkeypatch.delenv("S3_ENDPOINT", raising=False)
    monkeypatch.delenv("S3_SECURE", raising=False)
    monkeypatch.setenv("S3_ENDPOINT_URL", "http://minio:9000")
    monkeypatch.setenv("S3_ACCESS_KEY", "synthetic-access")
    monkeypatch.setenv("S3_SECRET_KEY", "synthetic-secret")
    monkeypatch.setenv("S3_REGION", "synthetic-region")

    attachment_client = falcon_consumers._get_attachment_storage_client()
    # Built once per process.
    assert falcon_consumers._get_attachment_storage_client() is attachment_client
    shared_client = storage_client.get_storage_client()
    assert built == [attachment_client, shared_client]

    # Same endpoint, credentials and region as the shared client.
    def connection_settings(client):
        settings = dict(client.kwargs)
        settings.pop("http_client")
        return client.endpoint, settings

    assert attachment_client.endpoint == "minio:9000"
    assert connection_settings(attachment_client) == connection_settings(shared_client)

    # Short transport limits for attachment reads only.
    attachment_pool = attachment_client.kwargs["http_client"].connection_pool_kw
    assert attachment_pool["timeout"].connect_timeout == 3
    assert attachment_pool["timeout"].read_timeout == 10
    assert attachment_pool["retries"].total == 1
    assert falcon_consumers.ATTACHMENT_READ_TIMEOUT_SECONDS == 10
    shared_pool = shared_client.kwargs["http_client"].connection_pool_kw
    assert shared_pool["timeout"].connect_timeout == 300
    assert shared_pool["timeout"].read_timeout == 300
    assert shared_pool["retries"].total == 5

    # A storage server asking to retry after 120 s gets no wait: the read
    # fails at once and the image is read again with the next message.
    import urllib3
    from urllib3.util import retry as urllib3_retry

    retries = attachment_pool["retries"]
    assert retries.respect_retry_after_header is False
    slept = []
    monkeypatch.setattr(urllib3_retry.time, "sleep", slept.append)
    busy = urllib3.response.HTTPResponse(status=503, headers={"Retry-After": "120"})
    retries.increment(method="GET", url="/uploads/key", response=busy).sleep(busy)
    assert all(seconds < 1 for seconds in slept)


def _clocked_read(monkeypatch, deadline, seconds_per_chunk):
    """Read a three-chunk image with a fake clock that each chunk read advances."""
    import types

    from tfc.settings.settings import UPLOAD_BUCKET_NAME

    clock = [0.0]
    monkeypatch.setattr(
        falcon_consumers, "time", types.SimpleNamespace(monotonic=lambda: clock[0])
    )
    body = b"x" * (3 * falcon_consumers._ATTACHMENT_READ_CHUNK_BYTES)

    class SlowObject(_FakeObject):
        reads = 0

        def read(self, amt=None):
            SlowObject.reads += 1
            clock[0] += seconds_per_chunk
            return super().read(amt)

    key = f"falcon-ai/slow/{uuid.uuid4()}/screenshot.png"
    stored = SlowObject(body)
    storage = _FakeStorage({(UPLOAD_BUCKET_NAME, key): stored})
    _use_storage(monkeypatch, storage)
    upload = types.SimpleNamespace(id=uuid.uuid4(), storage_key=key)
    result = FalconAIConsumer._read_attachment(upload, len(body), deadline=deadline)
    return result, stored, storage, SlowObject.reads


def test_a_slow_image_body_stops_at_the_read_deadline(monkeypatch):
    # Each chunk takes 6 s on the fake clock: the third chunk is not requested
    # once the 10 s deadline has passed.
    result, stored, _, reads = _clocked_read(monkeypatch, 10, 6)

    assert result is None
    assert reads == 2
    assert stored.closed and stored.released


def test_an_image_read_past_its_deadline_does_not_request_the_object(monkeypatch):
    result, _, storage, reads = _clocked_read(monkeypatch, 0, 6)

    assert result is None
    assert storage.calls == []
    assert reads == 0


def test_an_image_read_within_its_deadline_returns_the_whole_body(monkeypatch):
    result, stored, _, reads = _clocked_read(monkeypatch, 100, 6)

    assert base64.b64decode(result) == stored.body
    assert reads == 4


@pytest.mark.django_db(transaction=True)
def test_paused_image_read_does_not_hold_the_database_executor(
    user, workspace, monkeypatch
):
    from tfc.settings.settings import UPLOAD_BUCKET_NAME

    image = _image_upload(user, workspace)
    started = threading.Event()
    release = threading.Event()

    def before_read(object_key):
        started.set()
        assert release.wait(3), "test must release the image read"

    objects = {(UPLOAD_BUCKET_NAME, image.storage_key): _FakeObject(PNG_BYTES)}
    _use_storage(monkeypatch, _FakeStorage(objects, before_read=before_read))
    _block_browser_fetch(monkeypatch)
    consumer = _consumer(user, user.organization, workspace)

    async def load_while_probing():
        load = asyncio.create_task(consumer._load_file_contents([str(image.id)]))
        try:
            assert await asyncio.to_thread(started.wait, 2)
            # Thread-sensitive database work runs on the thread that called
            # async_to_sync: the same executor the attachment lookup used.
            assert (
                await asyncio.wait_for(database_sync_to_async(lambda: "ready")(), 0.3)
                == "ready"
            )
            assert not load.done()
        finally:
            release.set()
        return await asyncio.wait_for(load, 3)

    contents = async_to_sync(load_while_probing)()
    assert len(contents["images"]) == 1


def _frame_consumer():
    """A socket whose lookups are stubbed, to see what a chat frame reaches."""
    consumer = FalconAIConsumer()
    consumer.send_json = AsyncMock()
    consumer.close = AsyncMock()
    consumer._write_destination_available = AsyncMock(return_value=True)
    consumer._workspace_is_deactivated = AsyncMock(return_value=False)
    consumer._workspace_still_allowed = AsyncMock(return_value=True)
    consumer._chat_access_allowed = AsyncMock(return_value=True)
    consumer._owns_conversation = AsyncMock(return_value=True)
    consumer._load_file_contents = AsyncMock(return_value=dict(EMPTY_CONTENTS))
    consumer._get_files_metadata = AsyncMock(return_value=[])
    consumer._save_user_message = AsyncMock(return_value=None)
    return consumer


@pytest.mark.parametrize(
    "file_ids, error",
    [
        (None, None),
        ("not-a-list", "Invalid attachments"),
        ([123], "Invalid attachments"),
        (["not-a-uuid"], "Invalid attachments"),
    ],
    ids=["too-many", "not-a-list", "not-a-string", "not-a-uuid"],
)
def test_bad_attachment_list_is_refused_before_any_lookup(file_ids, error):
    if file_ids is None:
        cap = falcon_consumers.MAX_ATTACHMENTS_PER_MESSAGE
        file_ids = [str(uuid.uuid4()) for _ in range(cap + 1)]
        error = f"At most {cap} files can be attached to one message"
    consumer = _frame_consumer()
    conversation_id = str(uuid.uuid4())

    asyncio.run(
        consumer._handle_chat(
            {
                "conversation_id": conversation_id,
                "message": "hello",
                "file_ids": file_ids,
            }
        )
    )

    consumer.send_json.assert_awaited_once_with(
        {
            "type": "error",
            "data": {"error": error, "conversation_id": conversation_id},
        }
    )
    consumer._owns_conversation.assert_not_awaited()
    consumer._load_file_contents.assert_not_awaited()
    consumer._get_files_metadata.assert_not_awaited()


def test_repeated_attachment_ids_are_loaded_once():
    consumer = _frame_consumer()
    file_id = str(uuid.uuid4())

    asyncio.run(
        consumer._handle_chat(
            {
                "conversation_id": str(uuid.uuid4()),
                "message": "hello",
                "file_ids": [file_id, file_id.upper()],
            }
        )
    )

    consumer._load_file_contents.assert_awaited_once_with([file_id])
    consumer._get_files_metadata.assert_awaited_once_with([file_id])


@pytest.mark.django_db(transaction=True)
def test_unreadable_image_flag_is_sent_to_the_client_in_the_same_turn(
    user, workspace, monkeypatch
):
    image = _image_upload(user, workspace)
    _use_storage(monkeypatch, _FakeStorage(error=MinioException("synthetic")))
    _block_browser_fetch(monkeypatch)
    consumer = _consumer(user, user.organization, workspace)
    consumer.send_json = AsyncMock()
    consumer.close = AsyncMock()
    consumer._write_destination_available = AsyncMock(return_value=True)
    consumer._workspace_is_deactivated = AsyncMock(return_value=False)
    consumer._workspace_still_allowed = AsyncMock(return_value=True)
    consumer._chat_access_allowed = AsyncMock(return_value=True)
    consumer._owns_conversation = AsyncMock(return_value=True)
    # No saved message, so no agent run starts after the notice frame.
    consumer._save_user_message = AsyncMock(return_value=None)
    conversation_id = str(uuid.uuid4())

    async_to_sync(consumer._handle_chat)(
        {
            "conversation_id": conversation_id,
            "message": "what is in this screenshot?",
            "file_ids": [str(image.id)],
        }
    )

    consumer.send_json.assert_any_await(
        {
            "type": "file_notices",
            "data": {
                "conversation_id": conversation_id,
                "files": {str(image.id): {"load_error": True}},
            },
        }
    )
    notice = next(
        call.args[0]
        for call in consumer.send_json.await_args_list
        if call.args[0]["type"] == "file_notices"
    )
    # A message_id would make the client rename the streaming reply.
    assert "message_id" not in notice["data"]
    saved_files = consumer._save_user_message.await_args.args[2]
    assert saved_files[0]["load_error"] is True


def test_no_notice_frame_when_every_attachment_loads():
    consumer = _frame_consumer()

    asyncio.run(
        consumer._handle_chat(
            {
                "conversation_id": str(uuid.uuid4()),
                "message": "hello",
                "file_ids": [str(uuid.uuid4())],
            }
        )
    )

    sent_types = [call.args[0]["type"] for call in consumer.send_json.await_args_list]
    assert "file_notices" not in sent_types


@pytest.mark.django_db(transaction=True)
def test_slow_reads_in_one_org_do_not_starve_another_org(user, workspace, monkeypatch):
    from accounts.models.organization import Organization
    from accounts.models.organization_membership import OrganizationMembership
    from accounts.models.workspace import Workspace, WorkspaceMembership
    from tfc.constants.levels import Level
    from tfc.constants.roles import OrganizationRoles

    org_b = Organization.objects.create(name="Concurrent Org B")
    org_b_membership = OrganizationMembership._base_manager.create(
        user=user,
        organization=org_b,
        is_active=True,
        role=OrganizationRoles.ADMIN,
        level=Level.ADMIN,
    )
    ws_b = Workspace.no_workspace_objects.create(
        name="Concurrent WS B",
        organization=org_b,
        created_by=user,
        is_active=True,
        is_default=True,
    )
    WorkspaceMembership._base_manager.create(
        user=user,
        workspace=ws_b,
        organization_membership=org_b_membership,
        is_active=True,
        role=OrganizationRoles.WORKSPACE_ADMIN,
        level=Level.WORKSPACE_ADMIN,
    )
    slow_images, slow_objects = _stored_images(user, workspace, 6)
    fast_images, fast_objects = _stored_images(user, ws_b, 1)
    # Ensure fast image belongs to org_b (not user.organization).
    fast_images[0].organization = org_b
    fast_images[0].save(update_fields=["organization"])
    all_objects = {**slow_objects, **fast_objects}

    per_org_cap = getattr(
        falcon_consumers, "MAX_CONCURRENT_ATTACHMENT_READS_PER_ORG", 4
    )
    slow_keys = {img.storage_key for img in slow_images}
    started_four = threading.Barrier(per_org_cap + 1, timeout=5)
    release_slow = threading.Event()
    started_count = 0
    in_flight_slow = 0
    max_in_flight_slow = 0
    lock = threading.Lock()

    def before_read(key):
        nonlocal started_count, in_flight_slow, max_in_flight_slow
        if key in slow_keys:
            with lock:
                started_count += 1
                first_wave = started_count <= per_org_cap
                in_flight_slow += 1
                max_in_flight_slow = max(max_in_flight_slow, in_flight_slow)
            try:
                if first_wave:
                    started_four.wait()
                release_slow.wait(timeout=5)
            finally:
                with lock:
                    in_flight_slow -= 1

    _use_storage(monkeypatch, _FakeStorage(all_objects, before_read=before_read))
    monkeypatch.setattr(falcon_consumers, "ATTACHMENT_LOAD_DEADLINE_SECONDS", 2.0)
    monkeypatch.setattr(falcon_consumers, "ATTACHMENT_READ_TIMEOUT_SECONDS", 2.0)

    # Two sockets in org A fill the per-org cap (2 per socket x 2 sockets = 4).
    consumer_a1 = _consumer(user, workspace.organization, workspace)
    consumer_a2 = _consumer(user, workspace.organization, workspace)
    consumer_b = _consumer(user, org_b, ws_b)

    async def _run():
        task_a1 = asyncio.create_task(
            consumer_a1._load_file_contents([str(img.id) for img in slow_images[:3]])
        )
        task_a2 = asyncio.create_task(
            consumer_a2._load_file_contents([str(img.id) for img in slow_images[3:]])
        )
        await asyncio.to_thread(started_four.wait)
        try:
            res_b = await asyncio.wait_for(
                consumer_b._load_file_contents([str(fast_images[0].id)]),
                timeout=1.0,
            )
        finally:
            release_slow.set()
        await asyncio.gather(task_a1, task_a2)
        return res_b

    res_b = asyncio.run(_run())
    assert len(res_b["images"]) == 1
    assert max_in_flight_slow <= per_org_cap


class _TwoBucketStorage(_FakeStorage):
    """Answers a missing object with NoSuchKey, as real storage does."""

    def get_object(self, bucket_name, object_key):
        from minio.error import S3Error

        with self._lock:
            self.calls.append((bucket_name, object_key))
        if (bucket_name, object_key) not in self.objects:
            raise S3Error(
                code="NoSuchKey",
                message="missing",
                resource=object_key,
                request_id="req",
                host_id="host",
                response=None,
            )
        return self.objects[(bucket_name, object_key)]


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("stored_in", ["private", "legacy"])
def test_image_is_read_from_the_private_bucket_then_the_upload_bucket(
    user, workspace, monkeypatch, settings, stored_in
):
    """New uploads are in the private bucket; uploads stored before it existed are
    still found in the upload bucket."""
    from tfc.settings.settings import UPLOAD_BUCKET_NAME

    private_bucket = f"{UPLOAD_BUCKET_NAME}-attachments-private"
    settings.UPLOAD_BUCKET_NAME = UPLOAD_BUCKET_NAME
    settings.PRIVATE_STORAGE_BUCKET = private_bucket
    settings.PRIVATE_STORAGE_LEGACY_FALLBACK = True
    from tfc.utils import private_storage

    # Drop the one-bucket pin for this test.
    monkeypatch.setattr(
        private_storage, "resolve_private_bucket", _real_resolve_private_bucket
    )
    image = _image_upload(user, workspace)
    bucket = private_bucket if stored_in == "private" else UPLOAD_BUCKET_NAME
    stored = _FakeObject(PNG_BYTES)
    storage = _TwoBucketStorage({(bucket, image.storage_key): stored})
    _use_storage(monkeypatch, storage)
    _block_browser_fetch(monkeypatch)

    consumer = _consumer(user, user.organization, workspace)
    contents, _ = _lookups(consumer, [image.id])

    assert "could not be loaded" not in contents["text"]
    assert [image_block["source"]["data"] for image_block in contents["images"]] == [
        base64.b64encode(PNG_BYTES).decode("ascii")
    ]
    expected_calls = [(private_bucket, image.storage_key)]
    if stored_in == "legacy":
        expected_calls.append((UPLOAD_BUCKET_NAME, image.storage_key))
    assert storage.calls == expected_calls
