"""Eval media URLs: our own bucket is read by key, anything else is fetched.

A URL into the platform's upload bucket (a self-hosted MinIO recording, or an
S3 or GCS object of ours) is read with the storage client, never over HTTP,
and only for the organization its key belongs to. Every other URL goes through
the URL guard, which still refuses private and metadata addresses. Hosts, keys
and bytes are synthetic; nothing leaves the process.
"""

from collections.abc import Iterator
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from agentic_eval.core.utils.functions import read_media_url
from tfc.utils.ssrf_guard import SsrfBlocked, SsrfResponse
from tfc.utils.storage import OwnStorageAudioRefused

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
        # A recording under an id that is no project and no call.
        (
            f"http://minio:9000/{BUCKET}/call-recordings/{UNKNOWN_ID}/1_recording.mp3",
            ORG,
        ),
        # Keys that name no owner: an older upload, a rehosted recording
        # whose call had no project.
        (f"http://minio:9000/{BUCKET}/tempcust/{CALL}.png", ORG),
        (
            f"http://minio:9000/{BUCKET}/call-recordings/unknown-project/vapi/c/r.mp3",
            ORG,
        ),
        # An upload under another organization.
        (f"http://minio:9000/{BUCKET}/{OTHER_UPLOAD_KEY}", ORG),
        # A key outside the media namespaces.
        (f"http://minio:9000/{BUCKET}/backups/{CALL}.mp3", ORG),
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
