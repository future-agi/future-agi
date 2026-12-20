"""Storage endpoint settings that worked before endpoint validation keep working.

Validation must reject what cannot name a storage authority, not values that
installs already run with: a path prefix or trailing slash on MINIO_URL or
S3_ENDPOINT_URL, or the trailing newline a secret file or YAML block scalar
leaves. Every row below worked with the earlier parser. ``_earlier_parse_endpoint``
is a frozen copy of it, so each row is checked against both parsers, and against
the address the Minio SDK actually connects to.
"""

import importlib
import os
import uuid
from io import BytesIO
from urllib.parse import urlparse

import pytest
import requests
from minio import Minio

# The test compose MinIO; bin/test may move it (FI_TEST_MINIO_PORT).
_MINIO = f"localhost:{os.environ.get('FI_TEST_MINIO_PORT', '19005')}"


def _earlier_parse_endpoint(raw_endpoint):
    """tfc.utils.storage_client._parse_endpoint before endpoint validation."""
    if "://" in raw_endpoint:
        parsed = urlparse(raw_endpoint)
        return parsed.netloc or parsed.path, parsed.scheme == "https"
    return raw_endpoint, None


def _current_parse_endpoint(raw_endpoint):
    storage = importlib.import_module("tfc.utils.storage_client")
    return storage._parse_endpoint(raw_endpoint)


def _sdk_base_url(host, tls):
    """Where a Minio client built from a parsed endpoint sends bucket requests."""
    client = Minio(host, secure=bool(tls), region="us-east-1")
    url = client._base_url.build(
        method="HEAD", region="us-east-1", bucket_name="uploads"
    )
    return f"{url.scheme}://{url.netloc}{url.path}"


# (S3_ENDPOINT_URL, where the SDK sends a request for bucket "uploads")
CLIENT_ENDPOINTS = [
    ("minio:9000", "http://minio:9000/uploads"),
    ("minio:9000/", "http://minio:9000/uploads"),
    ("minio:9000\n", "http://minio:9000/uploads"),
    ("http://minio:9000", "http://minio:9000/uploads"),
    ("http://minio:9000/", "http://minio:9000/uploads"),
    ("http://minio:9000//", "http://minio:9000/uploads"),
    ("http://minio:9000/prefix", "http://minio:9000/uploads"),
    ("http://minio:9000/prefix/", "http://minio:9000/uploads"),
    ("http://minio:9000\n", "http://minio:9000/uploads"),
    ("http://minio:9000\r\n", "http://minio:9000/uploads"),
    (" http://minio:9000", "http://minio:9000/uploads"),
    ("\thttp://minio:9000\t", "http://minio:9000/uploads"),
    ("http://minio:9000?region=local", "http://minio:9000/uploads"),
    ("http://minio:9000#storage", "http://minio:9000/uploads"),
    ("https://storage.example.test:9443/", "https://storage.example.test:9443/uploads"),
    ("https://storage.example.test/minio", "https://storage.example.test/uploads"),
    ("HTTP://minio:9000", "http://minio:9000/uploads"),
    ("http://[::1]:9000/", "http://[::1]:9000/uploads"),
]

# (MINIO_URL, get_object_url("uploads", "notes.txt"))
PUBLIC_ENDPOINTS = [
    ("http://localhost:29005", "http://localhost:29005/uploads/notes.txt"),
    ("http://localhost:29005/", "http://localhost:29005/uploads/notes.txt"),
    ("http://localhost:29005/storage", "http://localhost:29005/uploads/notes.txt"),
    ("http://localhost:29005/storage/", "http://localhost:29005/uploads/notes.txt"),
    ("http://localhost:29005\n", "http://localhost:29005/uploads/notes.txt"),
    ("http://localhost:29005\r\n", "http://localhost:29005/uploads/notes.txt"),
    ("http://localhost:29005?x=1", "http://localhost:29005/uploads/notes.txt"),
    (
        "https://storage.example.test/minio",
        "https://storage.example.test/uploads/notes.txt",
    ),
    ("localhost:29005", "http://localhost:29005/uploads/notes.txt"),
]


@pytest.fixture
def minio_storage(monkeypatch):
    storage = importlib.import_module("tfc.utils.storage_client")
    monkeypatch.setattr(storage, "STORAGE_BACKEND", "minio")
    for name in ("S3_ENDPOINT", "S3_SECURE", "MINIO_URL", "S3_ENDPOINT_URL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("S3_ACCESS_KEY", "synthetic-access")
    monkeypatch.setenv("S3_SECRET_KEY", "synthetic-secret")
    monkeypatch.setenv("S3_REGION", "us-east-1")
    storage.reset_storage_client()
    yield storage
    storage.reset_storage_client()


@pytest.mark.parametrize(
    "parse", [_earlier_parse_endpoint, _current_parse_endpoint], ids=["earlier", "now"]
)
@pytest.mark.parametrize(("raw", "sdk_url"), CLIENT_ENDPOINTS)
def test_endpoint_reaches_the_same_storage_with_either_parser(parse, raw, sdk_url):
    assert _sdk_base_url(*parse(raw)) == sdk_url


@pytest.mark.parametrize(("raw", "sdk_url"), CLIENT_ENDPOINTS)
def test_storage_client_accepts_endpoint(minio_storage, monkeypatch, raw, sdk_url):
    monkeypatch.setenv("S3_ENDPOINT_URL", raw)
    client = minio_storage.get_storage_client()
    url = client._base_url.build(
        method="HEAD", region="us-east-1", bucket_name="uploads"
    )
    assert f"{url.scheme}://{url.netloc}{url.path}" == sdk_url


@pytest.mark.parametrize(("public_url", "object_url"), PUBLIC_ENDPOINTS)
def test_object_url_for_public_endpoint(
    minio_storage, monkeypatch, public_url, object_url
):
    monkeypatch.setenv("MINIO_URL", public_url)
    assert minio_storage.get_object_url("uploads", "notes.txt") == object_url


@pytest.mark.parametrize(("public_url", "object_url"), PUBLIC_ENDPOINTS)
def test_dataset_upload_returns_object_url(
    minio_storage, monkeypatch, public_url, object_url
):
    from model_hub.views.datasets.create import file_upload

    written = []

    class Client:
        def put_object(self, bucket_name, object_name, data, length, content_type):
            written.append((bucket_name, object_name, data.read()))

    monkeypatch.setenv("MINIO_URL", public_url)
    monkeypatch.setattr(file_upload, "UPLOAD_BUCKET_NAME", "uploads")
    monkeypatch.setattr(file_upload, "get_storage_client", Client)
    monkeypatch.setattr(file_upload, "ensure_bucket", lambda client, bucket: None)

    url = file_upload.upload_file_to_minio(BytesIO(b"a,b\n1,2\n"), "notes.txt")

    assert url == object_url
    assert written == [("uploads", "notes.txt", b"a,b\n1,2\n")]


@pytest.mark.parametrize(
    "file_name",
    ["forecast?.csv", "notes 2026 #1.csv", "50%2f.csv", "a\\b.csv", "..", "é.csv"],
)
def test_an_uploaded_dataset_file_is_read_back_from_its_url(
    minio_storage, monkeypatch, file_name
):
    from model_hub.views.datasets.create import file_upload

    payload: bytes = b"a,b\n1,2\n"
    stored: dict[str, bytes] = {}
    fetched: list[tuple[str, str]] = []

    class Client:
        def put_object(self, bucket_name, object_name, data, length, content_type):
            stored[object_name] = data.read()

        def fget_object(self, bucket_name, object_name, file_path):
            fetched.append((bucket_name, object_name))
            with open(file_path, "wb") as copy:
                copy.write(stored[object_name])

    client: Client = Client()
    monkeypatch.setenv("MINIO_URL", "http://localhost:29005")
    monkeypatch.setattr(file_upload, "UPLOAD_BUCKET_NAME", "uploads")
    monkeypatch.setattr(file_upload, "get_storage_client", lambda: client)
    monkeypatch.setattr(file_upload, "ensure_bucket", lambda *args: None)

    key: str = file_upload.dataset_file_key("org-1", file_name)
    url: str = file_upload.upload_file_to_minio(BytesIO(payload), key)
    path: str = file_upload.download_file_from_minio(
        url, file_name, organization_id="org-1"
    )
    try:
        with open(path, "rb") as copy:
            assert copy.read() == payload
    finally:
        os.remove(path)

    assert fetched == [("uploads", key)]
    assert list(stored) == [key]
    assert key.startswith("datasets/org-1/")


class _DatasetFiles:
    """A stand-in storage client holding dataset files by key."""

    def __init__(self, stored: dict[str, bytes]):
        self.stored = stored
        self.fetched: list[tuple[str, str]] = []

    def fget_object(self, bucket_name, object_name, file_path):
        self.fetched.append((bucket_name, object_name))
        with open(file_path, "wb") as copy:
            copy.write(self.stored[object_name])


@pytest.mark.parametrize(
    "file_name", ["forecast?.csv", "q?a?.csv", "?.csv", "notes#1?.csv", "é?.csv"]
)
def test_an_import_queued_by_an_earlier_release_reads_its_file(
    minio_storage, monkeypatch, file_name
):
    """An earlier release kept the uploaded name in the key as it was and
    queued the import with the URL get_object_url built for it."""
    from model_hub.views.datasets.create import file_upload

    payload: bytes = b"a,b\n1,2\n"
    key: str = f"datasets/org-1/{uuid.uuid4()}/{file_name}"
    client: _DatasetFiles = _DatasetFiles({key: payload})
    monkeypatch.setenv("MINIO_URL", "http://localhost:29005")
    monkeypatch.setattr(file_upload, "UPLOAD_BUCKET_NAME", "uploads")
    monkeypatch.setattr(file_upload, "get_storage_client", lambda: client)
    queued_url: str = minio_storage.get_object_url("uploads", key)
    assert file_upload.extract_object_key(queued_url, "uploads") is None

    path: str = file_upload.download_file_from_minio(
        queued_url, file_name, organization_id="org-1"
    )
    try:
        with open(path, "rb") as copy:
            assert copy.read() == payload
    finally:
        os.remove(path)
    assert client.fetched == [("uploads", key)]


@pytest.mark.parametrize(
    ("queued_url", "file_name"),
    [
        # Another host, and a bucket named later in the path.
        ("http://files.example.test/uploads/datasets/org-1/u/a?.csv", "a?.csv"),
        ("http://localhost:29005/other/uploads/datasets/org-1/u/a?.csv", "a?.csv"),
        # A user name.
        ("http://user@localhost:29005/uploads/datasets/org-1/u/a?.csv", "a?.csv"),
        # A query string that is not part of the stored name.
        ("http://localhost:29005/uploads/datasets/org-1/u/a.csv?x=1", "a.csv"),
        ("http://localhost:29005/uploads/datasets/org-1/u/a.csv?x=1", "b?x=1"),
        # A name with a separator or a dot segment, or encoded dot in folder.
        ("http://localhost:29005/uploads/datasets/org-1/u/../b?.csv", "../b?.csv"),
        ("http://localhost:29005/uploads/datasets/org-1/%2e%2e/a?.csv", "a?.csv"),
        ("http://localhost:29005/uploads/datasets/org-1/u/a\\?.csv", "a\\?.csv"),
        # Another layout or namespace.
        ("http://localhost:29005/uploads/datasets/org-1/a?.csv", "a?.csv"),
        ("http://localhost:29005/uploads/datasets/org-1/u/v/a?.csv", "a?.csv"),
        ("http://localhost:29005/uploads/tempcust/org-1/u/a?.csv", "a?.csv"),
    ],
)
def test_a_queued_import_is_read_under_the_same_rules(
    minio_storage, monkeypatch, queued_url, file_name
):
    # Only the name's "?" is read differently; nothing else of the URL is.
    from model_hub.views.datasets.create import file_upload

    client: _DatasetFiles = _DatasetFiles({})
    monkeypatch.setenv("MINIO_URL", "http://localhost:29005")
    monkeypatch.setattr(file_upload, "UPLOAD_BUCKET_NAME", "uploads")
    monkeypatch.setattr(file_upload, "get_storage_client", lambda: client)

    assert file_upload.queued_import_key(queued_url, file_name, "uploads") is None
    with pytest.raises(ValueError, match="does not contain an object key"):
        file_upload.download_file_from_minio(
            queued_url, file_name, organization_id="org-1"
        )
    assert client.fetched == []


@pytest.mark.parametrize(
    "file_name",
    [
        "report%2Ecsv",
        "dir%2ffile.csv",
        "sales%2F2026%2Ecsv",
    ],
)
def test_queued_import_with_literal_percent_2e_or_2f_is_read(
    minio_storage, monkeypatch, file_name
):
    from model_hub.views.datasets.create import file_upload

    folder: str = f"datasets/org-1/{uuid.uuid4()}"
    expected_key: str = f"{folder}/{file_name}"
    queued_url: str = f"http://localhost:29005/uploads/{expected_key}"
    client: _DatasetFiles = _DatasetFiles({expected_key: b"a,b\n1,2\n"})
    monkeypatch.setenv("MINIO_URL", "http://localhost:29005")
    monkeypatch.setattr(file_upload, "UPLOAD_BUCKET_NAME", "uploads")
    monkeypatch.setattr(file_upload, "get_storage_client", lambda: client)

    assert (
        file_upload.queued_import_key(queued_url, file_name, "uploads") == expected_key
    )
    path: str = file_upload.download_file_from_minio(
        queued_url, file_name, organization_id="org-1"
    )
    try:
        assert open(path, "rb").read() == b"a,b\n1,2\n"
    finally:
        os.unlink(path)
    assert client.fetched == [("uploads", expected_key)]


@pytest.mark.parametrize("queued", [False, True])
def test_a_dataset_file_is_read_only_for_its_own_organization(
    minio_storage, monkeypatch, queued
):
    """The import reads its file only as a dataset file of the dataset's
    organization, on the URL's own key and on a queued "?" name alike."""
    from model_hub.views.datasets.create import file_upload

    file_name: str = "forecast?.csv" if queued else "forecast.csv"
    folder: str = f"datasets/org-1/{uuid.uuid4()}"
    stored: dict[str, bytes] = {
        f"{folder}/{file_name}": b"a,b\n1,2\n",
        f"tempcust/org-1/{file_name}": b"a,b\n1,2\n",
        f"datasets/org-1/{file_name}": b"a,b\n1,2\n",
    }
    client: _DatasetFiles = _DatasetFiles(stored)
    monkeypatch.setenv("MINIO_URL", "http://localhost:29005")
    monkeypatch.setattr(file_upload, "UPLOAD_BUCKET_NAME", "uploads")
    monkeypatch.setattr(file_upload, "get_storage_client", lambda: client)
    own_url: str = minio_storage.get_object_url("uploads", f"{folder}/{file_name}")
    assert (file_upload.extract_object_key(own_url, "uploads") is None) is queued

    # Another organization's dataset, no organization, and an id that is not
    # one: nothing is read.
    for organization_id in ("org-2", "ORG-1", "", None, 1):
        with pytest.raises(ValueError, match="not available to this organization"):
            file_upload.download_file_from_minio(
                own_url, file_name, organization_id=organization_id
            )
    # Keys outside the dataset file layout are not read for any organization.
    for key in (f"tempcust/org-1/{file_name}", f"datasets/org-1/{file_name}"):
        url: str = minio_storage.get_object_url("uploads", key)
        with pytest.raises(ValueError):
            file_upload.download_file_from_minio(
                url, file_name, organization_id="org-1"
            )
    assert client.fetched == []

    path: str = file_upload.download_file_from_minio(
        own_url, file_name, organization_id="org-1"
    )
    os.remove(path)
    assert client.fetched == [("uploads", f"{folder}/{file_name}")]


@pytest.mark.parametrize(
    ("public_url", "internal_url"),
    [
        ("http://localhost:29005", "http://minio:9000"),
        ("http://localhost:29005/", "http://minio:9000/"),
        ("http://localhost:29005/storage", "http://minio:9000"),
        ("http://localhost:29005\n", "http://minio:9000\n"),
    ],
)
def test_stored_url_is_rewritten_to_internal_endpoint(
    minio_storage, monkeypatch, public_url, internal_url
):
    monkeypatch.setenv("MINIO_URL", public_url)
    monkeypatch.setenv("S3_ENDPOINT_URL", internal_url)
    stored = "http://localhost:29005/uploads/call.wav"
    assert minio_storage.server_reachable_url(stored) == (
        "http://minio:9000/uploads/call.wav"
    )


@pytest.mark.parametrize(
    ("public_url", "internal_url"),
    [
        ("", "http://minio:9000"),
        ("http://", "http://minio:9000"),
        ("http://localhost:29005", ""),
        ("http://localhost:29005", "http://"),
    ],
)
def test_stored_url_is_left_alone_without_both_endpoints(
    minio_storage, monkeypatch, public_url, internal_url
):
    # Callers fetch recordings with the result; an unusable setting leaves the
    # stored URL as it is rather than failing them.
    monkeypatch.setenv("MINIO_URL", public_url)
    monkeypatch.setenv("S3_ENDPOINT_URL", internal_url)
    stored = "http://localhost:29005/uploads/call.wav"
    assert minio_storage.server_reachable_url(stored) == stored


@pytest.mark.integration
@pytest.mark.parametrize(
    ("internal_url", "public_url"),
    [
        (f"http://{_MINIO}\n", f"http://{_MINIO}/storage/"),
        (f"http://{_MINIO}/", f"http://{_MINIO}\n"),
    ],
)
def test_dataset_upload_roundtrips_real_minio(
    minio_storage, monkeypatch, internal_url, public_url
):
    from model_hub.views.datasets.create import file_upload

    monkeypatch.setenv("S3_ENDPOINT_URL", internal_url)
    monkeypatch.setenv("MINIO_URL", public_url)
    monkeypatch.setenv("S3_ACCESS_KEY", "minioadmin")
    monkeypatch.setenv("S3_SECRET_KEY", "minioadmin")
    bucket = f"compat-upload-{uuid.uuid4().hex}"
    monkeypatch.setattr(file_upload, "UPLOAD_BUCKET_NAME", bucket)
    # Other storage tests reload the factory module; bind the current one.
    monkeypatch.setattr(
        file_upload, "get_storage_client", minio_storage.get_storage_client
    )
    monkeypatch.setattr(file_upload, "ensure_bucket", minio_storage.ensure_bucket)
    client = minio_storage.get_storage_client()
    key = "synthetic/notes.csv"
    payload = b"a,b\n1,2\n"
    try:
        url = file_upload.upload_file_to_minio(BytesIO(payload), key)
        assert url == f"http://{_MINIO}/{bucket}/{key}"
        reachable = minio_storage.server_reachable_url(url)
        with requests.get(reachable, timeout=10) as response:
            response.raise_for_status()
            assert response.content == payload
    finally:
        if client.bucket_exists(bucket):
            for item in client.list_objects(bucket, recursive=True):
                client.remove_object(bucket, item.object_name)
            client.remove_bucket(bucket)
