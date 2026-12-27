"""Uploads that are on two stores while they move from one to the other."""

import io
from types import SimpleNamespace

import pytest
import urllib3
from django.core.exceptions import ImproperlyConfigured
from minio import Minio
from minio.commonconfig import CopySource
from minio.deleteobjects import DeleteError, DeleteObject
from minio.error import S3Error
from structlog.testing import capture_logs
from urllib3.exceptions import MaxRetryError

from tfc.utils import private_storage, storage_client
from tfc.utils.storage_config import (
    LegacyStorageConfig,
    StorageConfigurationError,
    resolve_legacy_storage,
)
from tfc.utils.storage_fallback import FallbackStorage

BUCKET = "uploads"
OTHER_BUCKET = "other-uploads"
NOT_MOVING = "not-moving"
KEY = "tempcust/org-1/photo.png"
UNREACHABLE = MaxRetryError(None, "/", "unreachable")


def _s3_error(code):
    return S3Error(None, code, f"error: {code}", "key", "req-1", "host-1")


class _Body(io.BytesIO):
    released = False

    def release_conn(self):
        self.released = True


class _Store:
    """An object store in memory, with the calls it was sent.

    ``gcs`` answers a delete of a file that is not there with NoSuchKey, as
    GCS does; S3 says nothing.
    """

    def __init__(self, name):
        self.name = name
        self.buckets = {}
        self.calls = []
        self.fail = {}
        self.keeps = ()
        self.bodies = []

    def add(self, bucket, key, data=b"data", content_type="image/png", metadata=None):
        self.buckets.setdefault(bucket, {})[key] = (data, content_type, metadata or {})

    def keys(self, bucket):
        return sorted(self.buckets.get(bucket, {}))

    def _called(self, op, bucket, key=None):
        self.calls.append((op, bucket, key))
        error = self.fail.get(op)
        if error is not None:
            raise error

    def _bucket(self, bucket):
        if bucket not in self.buckets:
            raise _s3_error("NoSuchBucket")
        return self.buckets[bucket]

    def _found(self, bucket, key):
        if key not in self._bucket(bucket):
            raise _s3_error("NoSuchKey")
        return self.buckets[bucket][key]

    def get_object(self, bucket, key, offset=0, length=0, version_id=None):
        self._called("get_object", bucket, key)
        data = self._found(bucket, key)[0][offset:]
        body = _Body(data[:length] if length else data)
        self.bodies.append(body)
        return body

    def stat_object(self, bucket, key, version_id=None):
        self._called("stat_object", bucket, key)
        data, content_type, metadata = self._found(bucket, key)
        return SimpleNamespace(
            bucket_name=bucket,
            object_name=key,
            size=len(data),
            content_type=content_type,
            metadata={"etag": "abc", "x-goog-metageneration": "1", **metadata},
        )

    def fget_object(self, bucket, key, file_path):
        self._called("fget_object", bucket, key)
        with open(file_path, "wb") as target:
            target.write(self._found(bucket, key)[0])

    def presigned_get_object(self, bucket, key, **kwargs):
        self._called("presigned_get_object", bucket, key)
        return f"https://{self.name}/{bucket}/{key}?signed"

    def list_objects(self, bucket, prefix="", recursive=False, include_version=False):
        self._called("list_objects", bucket, prefix)
        for key in sorted(self._bucket(bucket)):
            if key.startswith(prefix):
                yield SimpleNamespace(
                    bucket_name=bucket, object_name=key, store=self.name
                )

    def put_object(self, bucket, key, data, length, content_type=None, metadata=None):
        self._called("put_object", bucket, key)
        self.add(bucket, key, data.read(length), content_type, metadata)
        return f"put:{key}"

    def copy_object(self, bucket, key, source, **kwargs):
        self._called("copy_object", bucket, key)
        self.add(bucket, key, *self._found(source.bucket_name, source.object_name))
        return f"copied:{key}"

    def remove_object(self, bucket, key, version_id=None):
        self._called("remove_object", bucket, key)
        if key not in self._bucket(bucket) and self.name == "gcs":
            raise _s3_error("NoSuchKey")
        self.buckets[bucket].pop(key, None)

    def remove_objects(self, bucket, objects):
        objects = list(objects)
        if not objects:
            return
        self._called("remove_objects", bucket)
        for item in objects:
            if item.name in self.keeps:
                yield DeleteError("AccessDenied", "kept", item.name, None)
            else:
                self._bucket(bucket).pop(item.name, None)

    def bucket_exists(self, bucket):
        return bucket in self.buckets


@pytest.fixture(params=["to-gcs", "to-s3"])
def stores(request):
    """Both directions: S3 holds the old files after the switch to GCS, and GCS
    is the second store before it and after a rollback."""
    names = ("gcs", "s3") if request.param == "to-gcs" else ("s3", "gcs")
    current, other = (_Store(name) for name in names)
    current.buckets[BUCKET] = {}
    other.buckets[OTHER_BUCKET] = {}
    config = LegacyStorageConfig(other.name, {BUCKET: OTHER_BUCKET})
    return SimpleNamespace(
        current=current, other=other, client=FallbackStorage(current, other, config)
    )


# --- Reads ----------------------------------------------------------------------


def test_a_file_on_the_current_store_is_read_there_alone(stores):
    stores.current.add(BUCKET, KEY, b"new")
    stores.other.add(OTHER_BUCKET, KEY, b"stale")

    assert stores.client.get_object(BUCKET, KEY).read() == b"new"
    assert stores.other.calls == []


def test_a_file_only_on_the_second_store_is_read_from_it(stores, tmp_path):
    stores.other.add(OTHER_BUCKET, KEY, b"0123456789")

    with capture_logs() as events:
        body = stores.client.get_object(BUCKET, KEY, offset=2, length=3)
    assert body.read() == b"234"
    assert stores.client.stat_object(BUCKET, KEY).size == 10
    stores.client.fget_object(BUCKET, KEY, str(tmp_path / "file"))
    assert (tmp_path / "file").read_bytes() == b"0123456789"

    [event] = [e for e in events if e["event"] == "storage_legacy_read"]
    assert (event["store"], event["prefix"]) == (stores.other.name, "tempcust")
    assert "photo.png" not in str(event)


def test_a_key_with_no_folder_is_not_logged(stores):
    stores.other.add(OTHER_BUCKET, "contract.pdf")

    with capture_logs() as events:
        stores.client.get_object(BUCKET, "contract.pdf")
    assert "contract.pdf" not in str(events)


@pytest.mark.parametrize("op", ["get_object", "stat_object"])
def test_a_file_in_neither_store_gives_the_current_stores_answer(stores, op):
    with pytest.raises(S3Error) as caught:
        getattr(stores.client, op)(BUCKET, KEY)
    assert caught.value.code == "NoSuchKey"


def test_an_error_other_than_missing_is_not_hidden_by_the_second_store(stores):
    stores.other.add(OTHER_BUCKET, KEY)
    stores.current.fail["get_object"] = _s3_error("AccessDenied")

    with pytest.raises(S3Error) as caught:
        stores.client.get_object(BUCKET, KEY)
    assert caught.value.code == "AccessDenied"
    assert stores.other.calls == []


def test_a_second_store_that_refuses_is_not_reported_as_a_missing_file(stores):
    stores.other.fail["get_object"] = _s3_error("AccessDenied")

    with capture_logs() as events, pytest.raises(S3Error) as caught:
        stores.client.get_object(BUCKET, KEY)
    assert caught.value.code == "AccessDenied"
    [event] = events
    assert (event["event"], event["code"]) == ("storage_legacy_refused", "AccessDenied")


def test_a_bucket_that_is_not_moving_never_reaches_the_second_store(stores):
    stores.current.add(NOT_MOVING, KEY)
    stores.other.add(NOT_MOVING, "only-here")
    client = stores.client

    with pytest.raises(S3Error):
        client.get_object(NOT_MOVING, "only-here")
    assert [item.object_name for item in client.list_objects(NOT_MOVING)] == [KEY]
    client.remove_object(NOT_MOVING, KEY)
    assert list(client.remove_objects(NOT_MOVING, [DeleteObject("only-here")])) == []
    assert stores.other.calls == []


def test_a_version_is_looked_for_on_the_store_that_made_it(stores):
    stores.other.add(OTHER_BUCKET, KEY)

    with pytest.raises(S3Error):
        stores.client.get_object(BUCKET, KEY, version_id="v1")
    assert stores.other.calls == []


def test_other_calls_are_the_current_stores_own(stores):
    assert stores.client.bucket_exists(BUCKET) is True
    assert stores.client.bucket_exists(OTHER_BUCKET) is False


# --- Signed links and listings --------------------------------------------------


def test_a_link_is_signed_for_the_store_that_has_the_file(stores):
    here, there = f"https://{stores.current.name}/", f"https://{stores.other.name}/"
    stores.other.add(OTHER_BUCKET, KEY)
    assert stores.client.presigned_get_object(BUCKET, KEY).startswith(there)

    stores.current.add(BUCKET, KEY)
    assert stores.client.presigned_get_object(BUCKET, KEY).startswith(here)
    assert stores.client.presigned_get_object(BUCKET, "nowhere").startswith(here)


@pytest.mark.parametrize("store", ["current", "other"])
@pytest.mark.parametrize("error", [_s3_error("AccessDenied"), UNREACHABLE])
def test_a_store_that_cannot_be_asked_does_not_stop_signing(stores, store, error):
    stores.other.add(OTHER_BUCKET, KEY)
    getattr(stores, store).fail["stat_object"] = error

    link = stores.client.presigned_get_object(BUCKET, KEY)
    assert link.startswith(f"https://{stores.current.name}/")


def test_a_listing_holds_the_files_of_both_stores_once_in_key_order(stores):
    for key in ("a/2", "a/3", "a/5"):
        stores.current.add(BUCKET, key)
    for key in ("a/1", "a/3", "a/4", "b/1"):
        stores.other.add(OTHER_BUCKET, key)

    listed = list(stores.client.list_objects(BUCKET, prefix="a/", recursive=True))

    assert [item.object_name for item in listed] == ["a/1", "a/2", "a/3", "a/4", "a/5"]
    assert listed[2].store == stores.current.name


def test_a_listing_works_while_one_store_has_no_bucket_yet(stores):
    stores.other.add(OTHER_BUCKET, "a/1")
    del stores.current.buckets[BUCKET]
    listed = stores.client.list_objects(BUCKET, prefix="a/")
    assert [item.object_name for item in listed] == ["a/1"]

    del stores.other.buckets[OTHER_BUCKET]
    with pytest.raises(S3Error) as caught:
        list(stores.client.list_objects(BUCKET, prefix="a/"))
    assert caught.value.code == "NoSuchBucket"


# --- Writes ---------------------------------------------------------------------


def test_new_files_are_written_to_the_current_store_only(stores):
    stores.client.put_object(BUCKET, KEY, io.BytesIO(b"new"), 3)

    assert stores.current.keys(BUCKET) == [KEY]
    assert stores.other.calls == []


def test_a_copy_of_a_file_only_the_second_store_has_brings_it_across(stores):
    stores.other.add(
        OTHER_BUCKET, "from", b"picture", "image/webp", {"x-amz-meta-owner": "o"}
    )

    stores.client.copy_object(BUCKET, "to", CopySource(BUCKET, "from"))

    assert stores.current.buckets[BUCKET]["to"] == (
        b"picture",
        "image/webp",
        {"x-amz-meta-owner": "o"},
    )
    [body] = stores.other.bodies
    assert body.closed and body.released


def test_a_copy_on_the_current_store_stays_there(stores):
    stores.current.add(BUCKET, "from", b"new")

    stores.client.copy_object(BUCKET, "to", CopySource(BUCKET, "from"))
    assert stores.other.calls == []


def test_a_conditional_copy_is_not_replaced_by_a_plain_one(stores):
    stores.other.add(OTHER_BUCKET, "from")

    with pytest.raises(S3Error):
        stores.client.copy_object(
            BUCKET, "to", CopySource(BUCKET, "from", match_etag="abc")
        )
    assert stores.current.keys(BUCKET) == []


# --- Deletes --------------------------------------------------------------------


@pytest.mark.parametrize("on_current", [True, False])
@pytest.mark.parametrize("on_other", [True, False])
@pytest.mark.parametrize("bulk", [True, False])
def test_a_delete_removes_the_file_from_both_stores(stores, on_current, on_other, bulk):
    if on_current:
        stores.current.add(BUCKET, KEY)
    if on_other:
        stores.other.add(OTHER_BUCKET, KEY)

    if bulk:
        assert list(stores.client.remove_objects(BUCKET, [DeleteObject(KEY)])) == []
    else:
        stores.client.remove_object(BUCKET, KEY)

    assert stores.current.keys(BUCKET) == []
    assert stores.other.keys(OTHER_BUCKET) == []


@pytest.mark.parametrize("error", [_s3_error("AccessDenied"), UNREACHABLE])
@pytest.mark.parametrize("bulk", [True, False])
def test_a_fault_in_the_second_store_is_reported_and_does_not_keep_the_file(
    stores, error, bulk
):
    stores.current.add(BUCKET, KEY)
    stores.other.add(OTHER_BUCKET, KEY)
    stores.other.fail = {"remove_object": error, "remove_objects": error}

    with pytest.raises(type(error)):
        if bulk:
            list(stores.client.remove_objects(BUCKET, [DeleteObject(KEY)]))
        else:
            stores.client.remove_object(BUCKET, KEY)

    assert stores.current.keys(BUCKET) == []
    # A caller that tries again still finds the copy that was kept.
    assert [item.object_name for item in stores.client.list_objects(BUCKET)] == [KEY]


@pytest.mark.parametrize("bulk", [True, False])
def test_a_wrong_name_for_the_second_bucket_is_not_a_finished_delete(stores, bulk):
    """Callers take NoSuchBucket for "nothing to delete"."""
    stores.current.add(BUCKET, KEY)
    del stores.other.buckets[OTHER_BUCKET]

    with pytest.raises(S3Error) as caught:
        if bulk:
            list(stores.client.remove_objects(BUCKET, [DeleteObject(KEY)]))
        else:
            stores.client.remove_object(BUCKET, KEY)
    assert caught.value.code == "LegacyBucketMissing"


def test_a_batch_delete_reports_each_file_either_store_kept_once(stores):
    for key in ("a", "b", "c", "d"):
        stores.current.add(BUCKET, key)
        stores.other.add(OTHER_BUCKET, key)
    stores.current.keeps = ("b", "c")
    stores.other.keeps = ("c", "d")

    errors = list(
        stores.client.remove_objects(BUCKET, [DeleteObject(k) for k in "abcd"])
    )

    assert sorted((e.name, e.code) for e in errors) == [
        ("b", "AccessDenied"),
        ("c", "AccessDenied"),
        ("d", "AccessDenied"),
    ]
    assert stores.current.keys(BUCKET) == ["b", "c"]
    assert stores.other.keys(OTHER_BUCKET) == ["c", "d"]


def test_a_long_delete_list_is_sent_in_batches_a_store_accepts(stores):
    keys = [f"k{number:04}" for number in range(2500)]
    for key in keys:
        stores.current.add(BUCKET, key)
        stores.other.add(OTHER_BUCKET, key)

    listed = (
        DeleteObject(item.object_name) for item in stores.client.list_objects(BUCKET)
    )
    assert list(stores.client.remove_objects(BUCKET, listed)) == []

    assert stores.current.keys(BUCKET) == stores.other.keys(OTHER_BUCKET) == []
    sent = [call for call in stores.other.calls if call[0] == "remove_objects"]
    assert len(sent) == 3


# --- Private files --------------------------------------------------------------


def test_a_private_file_is_found_in_the_second_stores_upload_bucket(
    stores, settings, monkeypatch
):
    """A private file saved before the private bucket existed is in the second
    store's upload bucket: two buckets, two stores."""
    settings.UPLOAD_BUCKET_NAME = BUCKET
    settings.PRIVATE_STORAGE_BUCKET = "private"
    settings.PRIVATE_STORAGE_LEGACY_FALLBACK = True
    monkeypatch.setattr(storage_client, "STORAGE_BACKEND", stores.current.name)
    key = "knowledge-base/kb/file.pdf"
    stores.current.buckets["private"] = {}
    stores.other.buckets["other-private"] = {}
    stores.other.add(OTHER_BUCKET, key, b"doc")
    client = FallbackStorage(
        stores.current,
        stores.other,
        LegacyStorageConfig(
            stores.other.name, {BUCKET: OTHER_BUCKET, "private": "other-private"}
        ),
    )

    assert private_storage.get_private_object(key, client=client).read() == b"doc"
    private_storage.remove_private_object(key, client=client)
    assert stores.other.keys(OTHER_BUCKET) == []


# --- Settings -------------------------------------------------------------------

STORE_SETTINGS = {
    "S3_ACCESS_KEY": "s3-id",
    "S3_SECRET_KEY": "s3-secret",
    "GCS_HMAC_ACCESS_KEY": "gcs-id",
    "GCS_HMAC_SECRET_KEY": "gcs-secret",
}


@pytest.fixture
def store_settings(monkeypatch, settings):
    for name in (
        *("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "S3_ENDPOINT", "S3_REGION"),
        *("S3_ENDPOINT_URL", "S3_SECURE", "STORAGE_LEGACY_BACKEND"),
        "STORAGE_LEGACY_BUCKETS",
    ):
        monkeypatch.delenv(name, raising=False)
    for name, value in STORE_SETTINGS.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-2")
    monkeypatch.setattr(storage_client, "STORAGE_BUNDLED", False)
    settings.UPLOAD_BUCKET_NAME = BUCKET
    settings.PRIVATE_STORAGE_BUCKET = "private"

    def use(backend, **env):
        monkeypatch.setattr(storage_client, "STORAGE_BACKEND", backend)
        for name, value in env.items():
            monkeypatch.setenv(name, value)

    return use


def test_no_setting_gives_the_plain_client(store_settings):
    store_settings("gcs")

    assert resolve_legacy_storage("gcs") is None
    client = storage_client.build_storage_client(urllib3.PoolManager())
    assert type(client) is Minio
    private_storage.check_private_storage_on_startup()


@pytest.mark.parametrize(
    ("backend", "legacy", "host", "legacy_host"),
    [
        ("gcs", "s3", "storage.googleapis.com", "amazonaws.com"),
        ("s3", "gcs", "amazonaws.com", "storage.googleapis.com"),
    ],
)
def test_the_settings_give_a_client_over_both_stores(
    store_settings, backend, legacy, host, legacy_host
):
    store_settings(
        backend,
        STORAGE_LEGACY_BACKEND=legacy,
        STORAGE_LEGACY_BUCKETS=f" {BUCKET}={OTHER_BUCKET}, private=other-private ",
    )

    client = storage_client.build_storage_client(urllib3.PoolManager())
    private_storage.check_private_storage_on_startup()

    assert isinstance(client, FallbackStorage)
    assert client._config == LegacyStorageConfig(
        legacy, {BUCKET: OTHER_BUCKET, "private": "other-private"}
    )
    assert client._primary._base_url.host.endswith(host)
    assert client._legacy._base_url.host.endswith(legacy_host)


PAIRS = f"{BUCKET}=b,private=c"


@pytest.mark.parametrize(
    ("backend", "env", "names"),
    [
        ("gcs", {"STORAGE_LEGACY_BACKEND": "s3"}, "STORAGE_LEGACY_BUCKETS"),
        ("gcs", {"STORAGE_LEGACY_BUCKETS": PAIRS}, "STORAGE_LEGACY_BACKEND"),
        *(
            (
                backend,
                {"STORAGE_LEGACY_BACKEND": legacy, "STORAGE_LEGACY_BUCKETS": PAIRS},
                "STORAGE_BACKEND",
            )
            for backend, legacy in (("gcs", "gcs"), ("minio", "s3"), ("gcs", "minio"))
        ),
        *(
            (
                "gcs",
                {"STORAGE_LEGACY_BACKEND": "s3", "STORAGE_LEGACY_BUCKETS": buckets},
                "STORAGE_LEGACY_BUCKETS",
            )
            for buckets in ("a", "a=", "a=b=c", f"{PAIRS},", f"{PAIRS},private=d")
        ),
        *(
            (
                backend,
                {
                    "STORAGE_LEGACY_BACKEND": legacy,
                    "STORAGE_LEGACY_BUCKETS": PAIRS,
                    missing: "",
                },
                missing,
            )
            for backend, legacy, missing in (
                ("s3", "gcs", "GCS_HMAC_ACCESS_KEY"),
                ("s3", "gcs", "GCS_HMAC_SECRET_KEY"),
                ("gcs", "s3", "S3_ACCESS_KEY"),
                ("gcs", "s3", "S3_SECRET_KEY"),
            )
        ),
    ],
)
def test_a_setting_that_cannot_be_used_stops_the_start(
    store_settings, backend, env, names
):
    store_settings(backend, **env)

    with pytest.raises(StorageConfigurationError, match=names):
        private_storage.check_private_storage_on_startup()
    with pytest.raises(StorageConfigurationError, match=names):
        storage_client.build_storage_client(urllib3.PoolManager())


@pytest.mark.parametrize(
    "buckets",
    [
        f"{BUCKET}={BUCKET}",
        "private=other-private",
        # The pair of the other direction, left unswapped by a rollback.
        f"{BUCKET}={BUCKET},other-private=private",
    ],
)
def test_a_pair_missing_for_either_upload_bucket_stops_the_start(
    store_settings, buckets
):
    store_settings("gcs", STORAGE_LEGACY_BACKEND="s3", STORAGE_LEGACY_BUCKETS=buckets)

    with pytest.raises(ImproperlyConfigured, match="STORAGE_LEGACY_BUCKETS"):
        private_storage.check_private_storage_on_startup()


# --- Links to copied files ------------------------------------------------------

OLD_KEY, NEW_KEY = "images/set-1/old/file", "images/set-2/new/file"
ON_S3 = "https://uploads.s3.us-east-2.amazonaws.com/"
ON_GCS = "https://storage.googleapis.com/uploads/"


@pytest.mark.parametrize("saved", [ON_S3, ON_GCS])
@pytest.mark.parametrize(("backend", "now"), [("s3", ON_S3), ("gcs", ON_GCS)])
def test_a_copied_file_is_linked_on_the_store_it_was_copied_to(
    store_settings, backend, now, saved
):
    store_settings(backend)
    text = f'{{"a": "{saved}{OLD_KEY}", "b": "{OLD_KEY}", "c": "{saved}images/other"}}'

    assert storage_client.relink_object(text, BUCKET, OLD_KEY, NEW_KEY) == (
        f'{{"a": "{now}{NEW_KEY}", "b": "{NEW_KEY}", "c": "{saved}images/other"}}'
    )


def test_a_copied_file_on_minio_keeps_its_address(store_settings):
    store_settings("minio")
    text = f"http://localhost:9005/uploads/{OLD_KEY}"

    assert storage_client.relink_object(text, BUCKET, OLD_KEY, NEW_KEY) == (
        f"http://localhost:9005/uploads/{NEW_KEY}"
    )
