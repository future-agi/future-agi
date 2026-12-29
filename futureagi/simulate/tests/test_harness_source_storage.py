import inspect
import re
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from simulate.services import (
    harness_designs,
    harness_releases,
    harness_source_reviews,
    harness_sources,
    harness_storage,
    hosted_harness_conversation,
    hosted_harness_gateway,
)
from simulate.services.harness_versioning import archives
from tfc.utils.storage_client import PRIVATE_PREFIXES

_ORG = SimpleNamespace(id="org", organization_id="org", workspace_id=None)
# Every key the harness writes for a customer, built by the code that writes it.
WRITTEN_KEYS = (
    archives.environment_key("org", "job", b"x"),
    archives.suite_key("org", "job", b"x"),
    archives.sealed_key("org", "job", b"x"),
    archives.pair_key("org", "job", b"x"),
    harness_releases._key(_ORG, "suite", "sha256:" + "0" * 64),
    harness_releases._parked_checkpoint_key(
        SimpleNamespace(organization_id="org", id="job"), "0" * 64
    ),
    harness_sources._snapshot_key(_ORG, "0" * 64),
    harness_source_reviews._staging_key(
        SimpleNamespace(organization_id="org", owner_id="owner", staged_digest="0")
    ),
    hosted_harness_conversation._workspace_object_key(
        SimpleNamespace(organization_id="org", id="chat"), "0"
    ),
)
# Keys written inline, read from the source so a new prefix fails here.
_INLINE = re.compile(r'f"(harness-[a-z-]+/)\{')


@pytest.mark.parametrize("key", WRITTEN_KEYS)
def test_harness_keys_are_never_served_anonymously(key):
    assert key.startswith(PRIVATE_PREFIXES)


@pytest.mark.parametrize(
    "module",
    [
        harness_designs,
        harness_releases,
        hosted_harness_gateway,
        hosted_harness_conversation,
    ],
)
def test_inline_harness_key_prefixes_are_private(module):
    prefixes = set(_INLINE.findall(inspect.getsource(module)))
    assert prefixes
    assert all(prefix.startswith(PRIVATE_PREFIXES) for prefix in prefixes)


def test_private_objects_use_private_bucket_or_legacy_fallback(settings, monkeypatch):
    from tfc.utils import private_storage, storage_client

    settings.UPLOAD_BUCKET_NAME = "uploads"
    settings.PRIVATE_STORAGE_BUCKET = ""
    client = Mock()
    monkeypatch.setattr(harness_storage, "get_storage_client", lambda: client)
    monkeypatch.setattr(storage_client, "ensure_private_bucket", Mock())
    private_storage.reset_private_storage_state()

    harness_storage.put_private(
        "harness-design-documents/org/doc.md", b"x", "text/plain"
    )
    assert client.put_object.call_args.kwargs["bucket_name"] == "uploads"
    assert (
        client.put_object.call_args.kwargs["object_name"]
        == "harness-design-documents/org/doc.md"
    )

    settings.PRIVATE_STORAGE_BUCKET = "uploads-private"
    harness_storage.put_private(
        "harness-design-documents/org/doc2.md", b"y", "text/plain"
    )
    assert client.put_object.call_args.kwargs["bucket_name"] == "uploads-private"
    assert (
        client.put_object.call_args.kwargs["object_name"]
        == "harness-design-documents/org/doc2.md"
    )

    with pytest.raises(ValueError):
        harness_storage.put_private("uploads/doc.md", b"x", "text/plain")


def test_presigned_private_url_requires_private_prefix(settings, monkeypatch):
    settings.UPLOAD_BUCKET_NAME = "uploads"
    settings.PRIVATE_STORAGE_BUCKET = ""
    presign = Mock(return_value="https://signed.example/media")
    monkeypatch.setattr(harness_storage, "get_presigned_object_url", presign)

    assert (
        harness_storage.presigned_private_url("harness-trial-media/org/job/abc")
        == "https://signed.example/media"
    )
    assert presign.call_args.args == ("uploads", "harness-trial-media/org/job/abc")

    with pytest.raises(ValueError):
        harness_storage.presigned_private_url("alk-harness/org/job/abc")


def test_harness_releases_upload_enforces_private_prefix(settings, monkeypatch):
    from tfc.utils import storage_client

    settings.UPLOAD_BUCKET_NAME = "uploads"
    settings.PRIVATE_STORAGE_BUCKET = "uploads-private"
    client = Mock()
    monkeypatch.setattr(harness_storage, "get_storage_client", lambda: client)
    monkeypatch.setattr(storage_client, "ensure_private_bucket", Mock())

    key = harness_releases._parked_checkpoint_key(
        SimpleNamespace(organization_id="org", id="job"), "0" * 64
    )
    harness_releases._upload(key, b"checkpoint")
    assert client.put_object.call_args.kwargs["bucket_name"] == "uploads-private"
    assert client.put_object.call_args.kwargs["object_name"] == key

    with pytest.raises(ValueError):
        harness_releases._upload("uploads/not-private.tar.gz", b"checkpoint")
