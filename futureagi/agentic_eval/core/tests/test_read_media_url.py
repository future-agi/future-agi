"""Eval media URLs: our own bucket is read by key, anything else is fetched.

A URL into the platform's upload bucket (a self-hosted MinIO recording, or an
S3 or GCS object of ours) is read with the storage client, never over HTTP,
and only for the organization its key belongs to. Media whose key names no
organization and that its link serves (generated speech and images, a dataset's
images and documents) is downloaded by that link on S3 and GCS, and read by key
on a self-hosted endpoint, which the URL guard refuses. A recording filed under
a voice provider's call id names nobody and is only downloaded by its link.
Every other URL goes through the guard, which still refuses private and metadata
addresses. Hosts, keys and bytes are synthetic; nothing leaves the process.
"""

import ipaddress
import socket
from collections.abc import Iterator
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

import pytest
import urllib3

from agentic_eval.core.utils.functions import _MEDIA_DOWNLOAD_MAX_BYTES, read_media_url
from tfc.utils.ssrf_guard import SsrfBlocked, SsrfResponse
from tfc.utils.storage import OwnStorageAudioRefused
from tfc.utils.storage_client import PRIVATE_PREFIXES, storage_endpoint_address

BUCKET = "fi-content-dev"
ORG = "33333333-3333-4333-8333-333333333333"
OTHER_ORG = "44444444-4444-4444-8444-444444444444"
PROJECT = "55555555-5555-4555-8555-555555555555"
OTHER_PROJECT = "66666666-6666-4666-8666-666666666666"
CALL = "9e9e9e9e-9e9e-4e9e-8e9e-9e9e9e9e9e9e"
AUDIO = b"synthetic-audio"
# A voice simulation's recording as the self-hosted stack stores it.
RECORDING_KEY = f"call-recordings/{PROJECT}/{CALL}.mp3"
OTHER_RECORDING_KEY = f"call-recordings/{OTHER_PROJECT}/{CALL}.mp3"
MINIO_RECORDING = f"http://minio:9000/{BUCKET}/{RECORDING_KEY}"
OWN_UPLOAD_KEY = f"tempcust/{ORG}/{CALL}.png"
OTHER_UPLOAD_KEY = f"tempcust/{OTHER_ORG}/{CALL}.png"
PROJECT_ORGANIZATIONS = {PROJECT: ORG, OTHER_PROJECT: OTHER_ORG}
# Recordings the LiveKit and Vapi writers keep under the simulated call.
OWN_CALL = "77777777-7777-4777-8777-777777777777"
OTHER_CALL = "88888888-8888-4888-8888-888888888888"
UNKNOWN_ID = "99999999-9999-4999-8999-999999999999"
CALL_ORGANIZATIONS = {OWN_CALL: ORG, OTHER_CALL: OTHER_ORG}
OWN_CALL_KEY = f"call-recordings/{OWN_CALL}/1700000000_recording.mp3"
OWN_LIVEKIT_KEY = f"call-recordings/{ORG}/{OWN_CALL}/20261224T080000_recording.mp3"
OWN_NO_PROJECT_KEY = f"call-recordings/unknown-project/vapi/{OWN_CALL}/v1-recording.mp3"
DATASET = "a1a1a1a1-a1a1-4a1a-8a1a-a1a1a1a1a1a1"
SLOT = "b2b2b2b2-b2b2-4b2b-8b2b-b2b2b2b2b2b2"
# Where object URLs point on hosted storage.
HOSTED_S3 = f"https://{BUCKET}.s3.us-east-1.amazonaws.com"
HOSTED_GCS = f"https://storage.googleapis.com/{BUCKET}"
# Where they point on the default self-hosted install.
SELF_HOSTED = f"http://localhost:9005/{BUCKET}"


@pytest.fixture
def storage(monkeypatch) -> Iterator[SimpleNamespace]:
    """Self-hosted MinIO: the storage client connects to http://minio:9000 and
    object URLs are made on http://localhost:9005. No connection is opened."""
    monkeypatch.delenv("S3_ENDPOINT", raising=False)
    monkeypatch.setenv("S3_ENDPOINT_URL", "http://minio:9000")
    monkeypatch.setenv("MINIO_URL", "http://localhost:9005")
    monkeypatch.setattr("tfc.settings.settings.MINIO_URL", "http://localhost:9005")
    client: MagicMock = MagicMock()
    client.get_object.return_value.read.side_effect = [AUDIO, b""]
    with (
        patch("tfc.utils.storage.UPLOAD_BUCKET_NAME", BUCKET),
        patch("tfc.utils.storage.get_storage_client", return_value=client),
        patch(
            "tfc.utils.storage._organization_of_project",
            side_effect=PROJECT_ORGANIZATIONS.get,
        ),
        patch(
            "tfc.utils.storage._organization_of_call",
            side_effect=CALL_ORGANIZATIONS.get,
        ),
        patch(
            "tfc.utils.storage._organization_exists",
            side_effect={ORG, OTHER_ORG}.__contains__,
        ),
        patch("tfc.utils.ssrf_guard._open_pinned_pool") as open_pool,
    ):
        yield SimpleNamespace(client=client, open_pool=open_pool)


@pytest.mark.parametrize(
    ("url", "key"),
    [
        (MINIO_RECORDING, RECORDING_KEY),
        # The same object on the browser-facing endpoint.
        (f"http://localhost:9005/{BUCKET}/{RECORDING_KEY}", RECORDING_KEY),
        # A recording kept under a call of the organization.
        (f"http://minio:9000/{BUCKET}/{OWN_CALL_KEY}", OWN_CALL_KEY),
        # A LiveKit recording, kept under the organization.
        (f"http://minio:9000/{BUCKET}/{OWN_LIVEKIT_KEY}", OWN_LIVEKIT_KEY),
        # A rehosted recording whose agent had no project.
        (f"http://minio:9000/{BUCKET}/{OWN_NO_PROJECT_KEY}", OWN_NO_PROJECT_KEY),
    ],
)
def test_own_org_minio_recording_is_read_by_key(storage, url, key):
    body, content_type = read_media_url(url, ORG)

    assert body == AUDIO
    assert content_type == "audio/mpeg"
    storage.client.get_object.assert_called_once_with(BUCKET, key)
    storage.open_pool.assert_not_called()


@pytest.mark.parametrize(
    ("url", "organization"),
    [
        # A recording of another organization's project.
        (f"http://minio:9000/{BUCKET}/{OTHER_RECORDING_KEY}", ORG),
        # A recording kept under another organization's call.
        (
            f"http://minio:9000/{BUCKET}/call-recordings/{OTHER_CALL}/1_recording.mp3",
            ORG,
        ),
        # The hosted link of a recording kept under another organization's
        # project, call or own id, as written, without dashes and encoded.
        (f"{HOSTED_S3}/{OTHER_RECORDING_KEY}", ORG),
        (f"{HOSTED_S3}/call-recordings/{OTHER_CALL}/r.mp3", ORG),
        (f"{HOSTED_S3}/call-recordings/{OTHER_ORG}/r.mp3", ORG),
        (f"{HOSTED_GCS}/call-recordings/{OTHER_ORG}/r.mp3", None),
        (f"{HOSTED_S3}/call-recordings/{OTHER_ORG.replace('-', '')}/r.mp3", ORG),
        (f"{HOSTED_S3}/call-recordings/%34{OTHER_ORG[1:]}/r.mp3", ORG),
        # Not the form of a recording under a provider's call id.
        (f"{HOSTED_S3}/call-recordings/{UNKNOWN_ID}/vapi/r.mp3", ORG),
        (f"{HOSTED_S3}/call-recordings/unknown-project/r.mp3", ORG),
        (f"{HOSTED_S3}/call-recordings/{UNKNOWN_ID}", ORG),
        # A recording kept under another organization, and a rehosted one with
        # no project whose call is another organization's.
        (
            f"http://minio:9000/{BUCKET}/call-recordings/{OTHER_ORG}/{OWN_CALL}/r.mp3",
            ORG,
        ),
        (
            f"http://minio:9000/{BUCKET}/call-recordings/unknown-project/vapi/"
            f"{OTHER_CALL}/r.mp3",
            ORG,
        ),
        # Keys that name no owner: a rehosted recording with no project and no
        # known call, audio cut for an evaluation.
        (
            f"http://minio:9000/{BUCKET}/call-recordings/unknown-project/vapi/c/r.mp3",
            ORG,
        ),
        (f"{HOSTED_S3}/tempaudio/{CALL}", ORG),
        # An upload under another organization.
        (f"http://minio:9000/{BUCKET}/{OTHER_UPLOAD_KEY}", ORG),
        (f"{HOSTED_S3}/{OTHER_UPLOAD_KEY}", ORG),
        (f"{HOSTED_GCS}/{OTHER_UPLOAD_KEY}", None),
        # Keys that only look like media stored without an owner: a name no
        # writer gives, a folder where the file is, a folder with no file.
        (f"{HOSTED_S3}/tempcust/notes.png", ORG),
        (f"{SELF_HOSTED}/tempcust/notes.png", ORG),
        (f"{HOSTED_S3}/tempcust/{CALL}.png/{CALL}.png", ORG),
        (f"{HOSTED_S3}/images", ORG),
        (f"{HOSTED_S3}/documents", ORG),
        # A key outside the media namespaces.
        (f"http://minio:9000/{BUCKET}/backups/{CALL}.mp3", ORG),
        (f"{HOSTED_S3}/backups/images/{CALL}.png", ORG),
        (f"{HOSTED_S3}/images-export/{CALL}.png", ORG),
        # No organization to check the key against.
        (MINIO_RECORDING, None),
        (f"http://minio:9000/{BUCKET}/{OWN_CALL_KEY}", None),
    ],
)
def test_own_storage_key_outside_the_org_is_turned_away(storage, url, organization):
    with pytest.raises(OwnStorageAudioRefused):
        read_media_url(url, organization)

    storage.client.get_object.assert_not_called()
    storage.open_pool.assert_not_called()


@pytest.mark.parametrize(
    "url",
    [
        "http://10.0.0.5/clip.png",
        "http://169.254.169.254/latest/meta-data/clip.png",
        "http://127.0.0.1:9000/clip.mp3",
        "http://[::1]/clip.png",
    ],
)
def test_private_and_metadata_urls_are_still_turned_away(storage, url):
    with pytest.raises(SsrfBlocked):
        read_media_url(url, ORG)

    storage.client.get_object.assert_not_called()
    storage.open_pool.assert_not_called()


@pytest.mark.parametrize(
    "url",
    [
        f"https://{BUCKET}.s3.amazonaws.com/{OWN_UPLOAD_KEY}",
        f"https://{BUCKET}.s3.us-east-1.amazonaws.com/{OWN_UPLOAD_KEY}",
        f"https://storage.googleapis.com/{BUCKET}/{OWN_UPLOAD_KEY}",
    ],
)
def test_own_s3_and_gcs_objects_are_read_by_key_for_their_org(storage, url):
    body, content_type = read_media_url(url, ORG)

    assert (body, content_type) == (AUDIO, "image/png")
    storage.client.get_object.assert_called_once_with(BUCKET, OWN_UPLOAD_KEY)
    with pytest.raises(OwnStorageAudioRefused):
        read_media_url(url, OTHER_ORG)
    storage.client.get_object.assert_called_once()
    storage.open_pool.assert_not_called()


# Media stored under a key that names no organization, with the type it was
# stored with.
LINK_SERVED_MEDIA = [
    # Speech and images a prompt column generated.
    (f"tempcust/{CALL}.mp3", "audio/mpeg"),
    (f"tempcust/{CALL}.png", "image/png"),
    # An image and a recording of a trace, copied before keys named an owner.
    (f"tempcust/{CALL}.jpeg", "image/jpeg"),
    (f"tempcust/{CALL}.wav", "audio/wav"),
    # Images of a dataset's list column; an imported one has a slot of its own.
    (f"images/{DATASET}/{CALL}", "image/webp"),
    (f"images/{DATASET}/{SLOT}/{CALL}", "image/png"),
    # A dataset's document.
    (f"documents/{DATASET}/{CALL}", "application/pdf"),
]
# Older call recordings, filed under the voice provider's own call id (a UUID
# from Vapi, not one from Retell).
PROVIDER_RECORDINGS = [
    f"call-recordings/{UNKNOWN_ID}/{CALL}.mp3",
    "call-recordings/call_0f0f0f0f0f0f0f0f/combined.mp3",
]
LINK_SERVED_MEDIA += [(key, "audio/mpeg") for key in PROVIDER_RECORDINGS]


@pytest.mark.parametrize("organization", [ORG, None])
@pytest.mark.parametrize("base", [HOSTED_S3, HOSTED_GCS])
@pytest.mark.parametrize(("key", "stored_type"), LINK_SERVED_MEDIA)
def test_media_stored_without_an_owner_is_downloaded_by_its_link(
    storage, base, key, stored_type, organization
):
    """It is read as a single cell is: through the URL guard, with no
    credentials of ours, and with the type the object was stored with (a
    dataset key has no extension to tell it from)."""
    url = f"{base}/{key}"
    headers = {"User-Agent": "FutureAGI-EvalAgent/1.0"}
    fetched = []

    def guarded_fetch(fetched_url, **kwargs):
        fetched.append((fetched_url, kwargs))
        return SsrfResponse(200, {"Content-Type": stored_type}, b"media", fetched_url)

    with patch("agentic_eval.core.utils.functions.safe_fetch", guarded_fetch):
        read = read_media_url(url, organization, headers=headers)

    assert read == (b"media", stored_type)
    ((fetched_url, kwargs),) = fetched
    assert (fetched_url, kwargs["headers"]) == (url, headers)
    assert kwargs["max_bytes"] == _MEDIA_DOWNLOAD_MAX_BYTES
    assert kwargs["refuse_address"] is storage_endpoint_address
    storage.client.get_object.assert_not_called()


def _answer(host: str, *args, **kwargs) -> list[tuple]:
    """getaddrinfo for our hosted bucket, the self-hosted endpoints and IP
    literals; nothing else resolves."""
    addresses = {
        f"{BUCKET}.s3.us-east-1.amazonaws.com": "8.8.8.8",
        "minio": "10.0.0.9",
        "localhost": "127.0.0.1",
        "files.example.test": "8.8.4.4",
    }
    try:
        address = str(ipaddress.ip_address(addresses.get(host, host)))
    except ValueError:
        raise socket.gaierror("synthetic: unknown host") from None
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, 0))]


def _upstream(status: int, body: bytes, headers: dict[str, str]) -> Mock:
    """A urllib3-like response from the pinned connection pool."""
    response: Mock = Mock()
    response.status = status
    response.headers = urllib3.HTTPHeaderDict(headers)
    response.stream.return_value = iter([body])
    return response


def test_the_url_guard_lets_our_hosted_bucket_through(storage):
    storage.open_pool.return_value.request.return_value = _upstream(
        200, AUDIO, {"Content-Type": "audio/mpeg"}
    )

    with patch("tfc.utils.ssrf_guard.socket.getaddrinfo", side_effect=_answer):
        read = read_media_url(f"{HOSTED_S3}/tempcust/{CALL}.mp3", ORG)

    assert read == (AUDIO, "audio/mpeg")
    storage.open_pool.assert_called_once()
    storage.client.get_object.assert_not_called()


@pytest.mark.parametrize("backend", ["s3", "gcs", "minio"])
@pytest.mark.parametrize("key", PROVIDER_RECORDINGS)
def test_a_provider_recording_is_never_read_with_our_keys(
    storage, monkeypatch, backend, key
):
    """Nothing says whose it is, so no more is read than its link gives: not
    when the bucket refuses the link, and not on a self-hosted endpoint with a
    private address, which the URL guard refuses."""
    monkeypatch.setattr("tfc.utils.storage_client.STORAGE_BACKEND", backend)
    storage.open_pool.return_value.request.return_value = _upstream(
        403, b"", {"Content-Type": "application/xml"}
    )

    with patch("tfc.utils.ssrf_guard.socket.getaddrinfo", side_effect=_answer):
        with pytest.raises(ValueError, match="403"):
            read_media_url(f"{HOSTED_S3}/{key}", ORG)
        with pytest.raises(SsrfBlocked):
            read_media_url(f"{SELF_HOSTED}/{key}", ORG)

    storage.open_pool.assert_called_once()
    storage.client.get_object.assert_not_called()


@pytest.mark.parametrize("status", [403, 404])
def test_media_its_link_does_not_serve_is_not_read_with_our_keys(storage, status):
    """A bucket that refuses the link (or an erased file) is not read around."""
    storage.open_pool.return_value.request.return_value = _upstream(
        status, b"", {"Content-Type": "application/xml"}
    )

    with patch("tfc.utils.ssrf_guard.socket.getaddrinfo", side_effect=_answer):
        with pytest.raises(ValueError, match=str(status)):
            read_media_url(f"{HOSTED_S3}/images/{DATASET}/{CALL}", ORG)

    storage.client.get_object.assert_not_called()


@pytest.mark.parametrize(
    ("backend", "base"),
    [
        # Our bucket on S3 and GCS under hosts that do not resolve here: a
        # region that does not exist, a trailing dot.
        ("gcs", HOSTED_GCS),
        ("s3", f"https://{BUCKET}.s3.nowhere-1.amazonaws.com"),
        ("s3", f"{HOSTED_S3}."),
        ("minio", f"{HOSTED_S3}."),
        # The self-hosted endpoint, which is ours by default on hosted too.
        ("s3", SELF_HOSTED),
        ("gcs", SELF_HOSTED),
    ],
)
@pytest.mark.parametrize("key", [f"tempcust/{CALL}.png", f"images/{DATASET}/{CALL}"])
def test_a_hosted_link_the_guard_refuses_is_not_read_with_our_keys(
    storage, monkeypatch, backend, base, key
):
    monkeypatch.setattr("tfc.utils.storage_client.STORAGE_BACKEND", backend)

    with patch("tfc.utils.ssrf_guard.socket.getaddrinfo", side_effect=_answer):
        with pytest.raises(SsrfBlocked):
            read_media_url(f"{base}/{key}", ORG)

    storage.open_pool.assert_not_called()
    storage.client.get_object.assert_not_called()


@pytest.mark.parametrize("organization", [ORG, None])
@pytest.mark.parametrize(
    "endpoint",
    [
        "http://minio:9000",
        "http://localhost:9005",
        # Object storage that browsers reach on a public host name.
        "https://files.example.test",
    ],
)
@pytest.mark.parametrize("key", [f"tempcust/{CALL}.png", f"images/{DATASET}/{CALL}"])
def test_self_hosted_media_without_an_owner_is_read_by_key(
    storage, monkeypatch, endpoint, key, organization
):
    """The URL guard would refuse the storage endpoint, so the object the link
    serves is read with the storage client, with its real type."""
    monkeypatch.setattr("tfc.utils.storage_client.STORAGE_BACKEND", "minio")
    monkeypatch.setenv("MINIO_URL", "https://files.example.test")
    png = b"\x89PNG\r\n\x1a\n"
    storage.client.get_object.return_value.read.side_effect = [png, b""]

    with patch("tfc.utils.ssrf_guard.socket.getaddrinfo", side_effect=_answer):
        read = read_media_url(f"{endpoint}/{BUCKET}/{key}", organization)

    assert read == (png, "image/png")
    storage.client.get_object.assert_called_once_with(BUCKET, key)
    storage.open_pool.assert_not_called()


def test_a_self_hosted_object_over_the_size_limit_is_not_returned(storage, monkeypatch):
    monkeypatch.setattr("tfc.utils.storage_client.STORAGE_BACKEND", "minio")
    with patch("tfc.utils.storage.MAX_AUDIO_FILE_SIZE", len(AUDIO) - 1):
        with pytest.raises(ValueError, match="maximum size"):
            read_media_url(f"{SELF_HOSTED}/tempcust/{CALL}.mp3", ORG)


@pytest.mark.parametrize(
    ("backend", "base"),
    [("s3", HOSTED_S3), ("gcs", HOSTED_GCS), ("minio", SELF_HOSTED)],
)
@pytest.mark.parametrize("prefix", PRIVATE_PREFIXES)
def test_a_private_folder_is_neither_read_nor_downloaded(
    storage, monkeypatch, backend, base, prefix
):
    monkeypatch.setattr("tfc.utils.storage_client.STORAGE_BACKEND", backend)
    keys = [
        f"{prefix}{ORG}/{CALL}.png",
        f"{prefix}{CALL}.png",
        f"{prefix}images/{DATASET}/{CALL}",
    ]
    with patch("agentic_eval.core.utils.functions.safe_fetch") as fetch:
        for key in keys:
            with pytest.raises(OwnStorageAudioRefused):
                read_media_url(f"{base}/{key}", ORG)

    fetch.assert_not_called()
    storage.client.get_object.assert_not_called()


@pytest.mark.parametrize(
    "url",
    [
        "https://other-bucket.s3.amazonaws.com/clip.png",
        "https://storage.googleapis.com/other-bucket/clip.png",
        "https://media.example.test/clip.png",
    ],
)
def test_other_s3_gcs_and_web_urls_go_through_the_url_guard(storage, url):
    fetched = []

    def guarded_fetch(fetched_url, **kwargs):
        fetched.append((fetched_url, kwargs["headers"], kwargs["refuse_address"]))
        return SsrfResponse(200, {"Content-Type": "image/png"}, b"png", fetched_url)

    headers = {"User-Agent": "FutureAGI-EvalAgent/1.0"}
    with patch("agentic_eval.core.utils.functions.safe_fetch", guarded_fetch):
        assert read_media_url(url, ORG, headers=headers) == (b"png", "image/png")

    ((fetched_url, sent_headers, refuse_address),) = fetched
    assert (fetched_url, sent_headers) == (url, headers)
    assert refuse_address is not None
    storage.client.get_object.assert_not_called()


@pytest.mark.parametrize(
    "url",
    [
        # Our endpoint written as a user name, as a subdomain of another host,
        # and look-alikes of our S3 and GCS hosts.
        f"http://minio:9000@media.example.test/{BUCKET}/{RECORDING_KEY}",
        f"http://minio.media.example.test:9000/{BUCKET}/{RECORDING_KEY}",
        f"https://{BUCKET}.s3.amazonaws.com.media.example.test/{OWN_UPLOAD_KEY}",
        f"https://storage.googleapis.com.media.example.test/{BUCKET}/{OWN_UPLOAD_KEY}",
    ],
)
def test_a_lookalike_of_our_storage_is_not_read_by_key(storage, url):
    fetched = []

    def guarded_fetch(fetched_url, **kwargs):
        fetched.append(fetched_url)
        raise SsrfBlocked("synthetic: the URL guard decides")

    with patch("agentic_eval.core.utils.functions.safe_fetch", guarded_fetch):
        with pytest.raises(SsrfBlocked):
            read_media_url(url, ORG)

    assert fetched == [url]
    storage.client.get_object.assert_not_called()


@pytest.mark.parametrize(
    "url",
    [
        # Our endpoint, but no key parses: a query string, a user name, a
        # traversal written plainly and encoded, and another port.
        f"{MINIO_RECORDING}?v=1",
        f"http://reader@minio:9000/{BUCKET}/{RECORDING_KEY}",
        f"http://minio:9000/{BUCKET}/tempcust/{ORG}/../{OTHER_UPLOAD_KEY}",
        f"http://minio:9000/{BUCKET}/tempcust/{ORG}/%2e%2e/{OTHER_UPLOAD_KEY}",
        f"http://minio:9001/{BUCKET}/{RECORDING_KEY}",
        # The same forms of a link that would be downloaded: leaving its folder
        # for a private one, plainly and encoded, among them.
        f"{HOSTED_S3}/tempcust/{CALL}.png?v=1",
        f"https://reader@storage.googleapis.com/{BUCKET}/images/{DATASET}/{CALL}",
        f"https://storage.googleapis.com:8443/{BUCKET}/images/{DATASET}/{CALL}",
        f"{HOSTED_S3}/images/../harness-sources/{ORG}/{CALL}.png",
        f"{HOSTED_S3}/images/%2e%2e/harness-sources/{ORG}/{CALL}.png",
        f"{SELF_HOSTED}/images/../harness-sources/{ORG}/{CALL}.png",
        f"{SELF_HOSTED}/images/%2e%2e/harness-sources/{ORG}/{CALL}.png",
        f"{HOSTED_S3}/documents/..%2Fknowledge-base/{CALL}/notes.pdf",
        f"{HOSTED_S3}/images//{CALL}.png",
    ],
)
def test_our_storage_with_no_readable_key_is_refused_not_downloaded(storage, url):
    with patch("agentic_eval.core.utils.functions.safe_fetch") as fetch:
        with pytest.raises(OwnStorageAudioRefused):
            read_media_url(url, ORG)

    fetch.assert_not_called()
    storage.client.get_object.assert_not_called()


def test_our_endpoint_in_upper_case_is_still_read_by_key(storage):
    url = f"http://MINIO:9000/{BUCKET}/{RECORDING_KEY}"

    assert read_media_url(url, ORG) == (AUDIO, "audio/mpeg")
    storage.client.get_object.assert_called_once_with(BUCKET, RECORDING_KEY)


def test_an_llm_audio_input_in_our_bucket_is_read_by_key_for_its_org(storage):
    """The model call's audio input in the platform's own bucket is read by key
    for the LLM's organization, never downloaded; another organization's
    recording is not read."""
    from agentic_eval.core.llm.llm import LLM

    # The silence padding needs audio tools; the stand-in marks its output.
    with (
        patch("tfc.utils.storage._is_mp3_bytes", return_value=True),
        patch(
            "tfc.utils.storage._ensure_min_duration",
            side_effect=lambda data, seconds: b"padded:" + data,
        ) as pad,
    ):
        body = LLM._process_audio_input(SimpleNamespace(org_id=ORG), MINIO_RECORDING)
        with pytest.raises(OwnStorageAudioRefused):
            LLM._process_audio_input(SimpleNamespace(org_id=OTHER_ORG), MINIO_RECORDING)

    # Padded to the minimum length like a downloaded recording.
    assert body == b"padded:" + AUDIO
    pad.assert_called_once_with(AUDIO, 1.0)
    storage.client.get_object.assert_called_once_with(BUCKET, RECORDING_KEY)
    storage.open_pool.assert_not_called()
