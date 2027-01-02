"""One reading of a storage URL for routing and for keys.

``is_own_storage_url`` (which decides that a URL is read with the storage
client, never over HTTP) and ``extract_object_key`` (which gives the key that
is checked and read) both read a URL with ``own_bucket_path``, so they agree
on MINIO_URL's path prefix, on IDNA host forms, on ports and on MINIO_URL's
defaults. Hosts, ids and bytes are synthetic.
"""

from collections.abc import Callable, Iterator
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from tfc.utils import storage_client
from tfc.utils.storage import (
    OwnStorageAudioRefused,
    audio_bytes_from_url_or_base64,
    is_own_storage_url,
)
from tfc.utils.storage_client import extract_object_key, public_base_url

BUCKET = "fi-content-dev"
ORG = "33333333-3333-4333-8333-333333333333"
OTHER_ORG = "44444444-4444-4444-8444-444444444444"
UPLOAD = "9e9e9e9e-9e9e-4e9e-8e9e-9e9e9e9e9e9e"
AUDIO = b"synthetic-audio"
# An upload of ORG's and a Falcon attachment (not media for the audio readers).
OWN_AUDIO_KEY = f"tempcust/{ORG}/{UPLOAD}.mp3"
FALCON_KEY = f"falcon-ai/{ORG}/{UPLOAD}/notes.mp3"


@pytest.fixture
def endpoints(monkeypatch) -> Callable[..., None]:
    """Sets the storage endpoint settings: MINIO_URL in the environment and in
    tfc.settings.settings (the same value unless ``settings_minio_url`` is
    given), S3_ENDPOINT_URL and S3_ENDPOINT. Anything not given is unset."""

    def configure(
        minio_url: str | None = None,
        *,
        settings_minio_url: str | None = None,
        s3_endpoint_url: str | None = None,
        s3_endpoint: str | None = None,
    ) -> None:
        for name, value in (
            ("MINIO_URL", minio_url),
            ("S3_ENDPOINT_URL", s3_endpoint_url),
            ("S3_ENDPOINT", s3_endpoint),
        ):
            if value is None:
                monkeypatch.delenv(name, raising=False)
            else:
                monkeypatch.setenv(name, value)
        setting: str = settings_minio_url or minio_url or ""
        monkeypatch.setattr("tfc.settings.settings.MINIO_URL", setting)

    return configure


@pytest.fixture
def reader() -> Iterator[SimpleNamespace]:
    """The upload bucket held by a stand-in storage client; any HTTP download
    is recorded and fails."""

    def get_object(bucket: str, key: str) -> MagicMock:
        response: MagicMock = MagicMock()
        response.read.side_effect = [AUDIO, b""]
        return response

    client: MagicMock = MagicMock()
    client.get_object.side_effect = get_object
    with (
        patch("tfc.utils.storage.UPLOAD_BUCKET_NAME", BUCKET),
        patch("tfc.utils.storage.get_storage_client", return_value=client),
        patch("tfc.utils.storage._ensure_min_duration", lambda audio, _: audio),
        patch("tfc.utils.storage._ssrf_safe_get") as safe_get,
        patch(
            "tfc.utils.storage.download_audio_from_url", return_value=b"downloaded"
        ) as download,
    ):
        yield SimpleNamespace(client=client, safe_get=safe_get, download=download)


def _read(url: str, organization_id: str | None = ORG) -> bytes:
    return audio_bytes_from_url_or_base64(
        url,
        min_duration_seconds=None,
        pad_silence=False,
        organization_id=organization_id,
    )


def _agree(url: str) -> str | None:
    """The key of ``url``, after checking that routing says the same: a URL
    with a key is routed to the storage client."""
    key: str | None = extract_object_key(url, BUCKET)
    if key is not None:
        assert is_own_storage_url(url, BUCKET), url
    return key


# --------------------------------------------------------------------------- #
# MinIO behind a reverse-proxy path prefix
# --------------------------------------------------------------------------- #
PREFIXED = "https://files.example.test/minio"


def test_falcons_url_behind_the_path_prefix_is_own_storage(endpoints):
    endpoints(PREFIXED)
    # Falcon's upload URL keeps MINIO_URL's path prefix (ee.falcon_ai.views).
    falcon_url: str = f"{public_base_url(PREFIXED)}/{BUCKET}/{FALCON_KEY}"
    assert falcon_url == f"{PREFIXED}/{BUCKET}/{FALCON_KEY}"
    # get_object_url's form, at the root of the host, is ours as well.
    root_url: str = f"https://files.example.test/{BUCKET}/{FALCON_KEY}"
    for url in (falcon_url, root_url):
        assert is_own_storage_url(url, BUCKET), url
        assert _agree(url) == FALCON_KEY, url

    # Another prefix, or the bucket further down the path, is not.
    for url in (
        f"https://files.example.test/other/{BUCKET}/{FALCON_KEY}",
        f"{PREFIXED}/other/{BUCKET}/{FALCON_KEY}",
        f"{PREFIXED}x/{BUCKET}/{FALCON_KEY}",
    ):
        assert not is_own_storage_url(url, BUCKET), url
        assert extract_object_key(url, BUCKET) is None, url


def test_audio_behind_the_path_prefix_is_read_only_through_the_gate(endpoints, reader):
    endpoints(PREFIXED)
    base: str = f"{PREFIXED}/{BUCKET}/"

    assert _read(f"{base}{OWN_AUDIO_KEY}") == AUDIO
    # Not media, or another organization's: refused before any read, never
    # downloaded over HTTP as an external URL.
    for key in (FALCON_KEY, f"tempcust/{OTHER_ORG}/{UPLOAD}.mp3"):
        with pytest.raises(OwnStorageAudioRefused):
            _read(f"{base}{key}")
    reader.client.get_object.assert_called_once_with(BUCKET, OWN_AUDIO_KEY)
    reader.safe_get.assert_not_called()
    reader.download.assert_not_called()


# --------------------------------------------------------------------------- #
# Hosts and ports: IDNA, S3_ENDPOINT, a scheme's default port
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    "configured",
    ["https://münchen.example:9443", "https://xn--mnchen-3ya.example:9443"],
)
@pytest.mark.parametrize(
    "host", ["münchen.example", "xn--mnchen-3ya.example", "XN--MNCHEN-3YA.example"]
)
def test_an_idn_host_is_ours_in_either_form(endpoints, configured, host):
    endpoints(configured)
    url: str = f"https://{host}:9443/{BUCKET}/{OWN_AUDIO_KEY}"
    assert is_own_storage_url(url, BUCKET)
    assert _agree(url) == OWN_AUDIO_KEY


def test_the_bucket_on_another_port_of_a_storage_host_is_never_downloaded(
    endpoints, reader
):
    endpoints("http://localhost:9005", s3_endpoint="minio.example.test:9000")
    own: str = f"http://minio.example.test:9000/{BUCKET}/{OWN_AUDIO_KEY}"
    other: str = f"http://minio.example.test:9100/{BUCKET}/{OWN_AUDIO_KEY}"
    assert is_own_storage_url(own, BUCKET) and _agree(own) == OWN_AUDIO_KEY
    # The bucket on another port of that host is ours too: routed to the
    # storage client, where no key reads from it, so it is refused.
    assert is_own_storage_url(other, BUCKET)
    assert extract_object_key(other, BUCKET) is None
    with pytest.raises(OwnStorageAudioRefused):
        _read(other)
    reader.download.assert_not_called()
    reader.safe_get.assert_not_called()

    # A path on another port that does not name the bucket is another
    # service's: downloaded as any other URL is, with the reader's checks on.
    service: str = "http://minio.example.test:9100/recordings/take.mp3"
    assert not is_own_storage_url(service, BUCKET)
    assert _read(service) == b"downloaded"
    reader.download.assert_called_once()
    assert reader.download.call_args.kwargs["audio_url"] == service
    assert reader.download.call_args.kwargs["refuse_own_storage"] is True
    reader.client.get_object.assert_not_called()


def test_a_tls_endpoint_set_without_a_scheme_is_ours_on_its_own_port(
    endpoints, reader, monkeypatch
):
    # The storage client connects to a bare S3_ENDPOINT with TLS when
    # S3_SECURE says so: https on port 443, written with or without the port.
    endpoints("http://localhost:9005", s3_endpoint="files.example.test:443")
    monkeypatch.setenv("S3_SECURE", "true")
    for base in ("https://files.example.test", "https://files.example.test:443"):
        url: str = f"{base}/{BUCKET}/{OWN_AUDIO_KEY}"
        assert is_own_storage_url(url, BUCKET), url
        assert _agree(url) == OWN_AUDIO_KEY, url
        with pytest.raises(OwnStorageAudioRefused):
            _read(f"{base}/{BUCKET}/tempcust/{OTHER_ORG}/{UPLOAD}.mp3")
    # Port 80 of that host is not where the client connects: no key reads.
    plain: str = f"http://files.example.test/{BUCKET}/{OWN_AUDIO_KEY}"
    assert is_own_storage_url(plain, BUCKET)
    assert extract_object_key(plain, BUCKET) is None
    reader.download.assert_not_called()
    reader.safe_get.assert_not_called()


def test_an_ipv6_storage_host_is_ours_in_any_spelling(endpoints, reader):
    endpoints("http://[2001:db8::10]:9000")
    for host in ("[2001:db8::10]", "[2001:db8:0:0:0:0:0:10]", "[2001:0DB8::0010]"):
        url: str = f"http://{host}:9000/{BUCKET}/{OWN_AUDIO_KEY}"
        assert is_own_storage_url(url, BUCKET), url
        assert _agree(url) == OWN_AUDIO_KEY, url
        with pytest.raises(OwnStorageAudioRefused):
            _read(f"http://{host}:9000/{BUCKET}/tempcust/{OTHER_ORG}/{UPLOAD}.mp3")
    reader.download.assert_not_called()
    reader.safe_get.assert_not_called()


@pytest.mark.parametrize(
    "url",
    [
        # Empty and dot segments, a parent segment, and separators or dots
        # written encoded, before the bucket: a proxy may serve each as the
        # bucket's object.
        f"https://files.example.test//{BUCKET}/{OWN_AUDIO_KEY}",
        f"https://files.example.test/./{BUCKET}/{OWN_AUDIO_KEY}",
        f"https://files.example.test/x/../{BUCKET}/{OWN_AUDIO_KEY}",
        f"https://files.example.test/%2e/{BUCKET}/{OWN_AUDIO_KEY}",
        f"https://files.example.test/minio%2F{BUCKET}/{OWN_AUDIO_KEY}",
        f"https://files.example.test/minio/.%2E/minio/{BUCKET}/{OWN_AUDIO_KEY}",
        f"https://files.example.test:8443/x/../{BUCKET}/{OWN_AUDIO_KEY}",
    ],
)
def test_a_path_a_proxy_may_serve_as_the_bucket_is_never_downloaded(
    endpoints, reader, url
):
    endpoints(PREFIXED)
    with pytest.raises(OwnStorageAudioRefused):
        _read(url)
    reader.client.get_object.assert_not_called()
    reader.download.assert_not_called()
    reader.safe_get.assert_not_called()


@pytest.mark.parametrize(
    "url",
    [
        f"https://files.example.test:0/{BUCKET}/{OWN_AUDIO_KEY}",
        f"https://files.example.test:65536/{BUCKET}/{OWN_AUDIO_KEY}",
        f"https://files.example.test:x/{BUCKET}/{OWN_AUDIO_KEY}",
        "https://audio.example.test:0/take.mp3",
    ],
)
def test_a_port_that_is_not_one_is_refused_before_routing(endpoints, reader, url):
    endpoints("https://files.example.test")
    with pytest.raises(ValueError, match="valid port"):
        _read(url)
    reader.client.get_object.assert_not_called()
    reader.download.assert_not_called()
    reader.safe_get.assert_not_called()


def test_a_mount_named_like_the_bucket_gives_the_written_key(
    endpoints, reader, monkeypatch
):
    # MINIO_URL's path prefix is the bucket's name. Falcon's URL keeps the
    # prefix; get_object_url's is at the root. Both read back the key written.
    mounted: str = f"https://files.example.test/{BUCKET}"
    endpoints(mounted)
    monkeypatch.setattr(storage_client, "STORAGE_BACKEND", "minio")
    falcon_url: str = f"{public_base_url(mounted)}/{BUCKET}/{OWN_AUDIO_KEY}"
    root_url: str = storage_client.get_object_url(BUCKET, OWN_AUDIO_KEY)
    assert falcon_url == f"https://files.example.test/{BUCKET}/{BUCKET}/{OWN_AUDIO_KEY}"
    assert root_url == f"https://files.example.test/{BUCKET}/{OWN_AUDIO_KEY}"
    for url in (falcon_url, root_url):
        assert _agree(url) == OWN_AUDIO_KEY, url
        assert _read(url) == AUDIO
    assert reader.client.get_object.call_count == 2
    reader.client.get_object.assert_called_with(BUCKET, OWN_AUDIO_KEY)
    reader.download.assert_not_called()


def test_an_organization_that_is_not_an_id_reads_nothing_of_ours(endpoints, reader):
    from accounts.models.organization import Organization

    endpoints("https://files.example.test")
    organization: Organization = Organization(name="Synthetic reader org")
    base: str = f"https://files.example.test/{BUCKET}"
    own_key: str = f"tempcust/{organization.id}/{UPLOAD}.mp3"
    other_key: str = f"tempcust/{OTHER_ORG}/{UPLOAD}.mp3"

    # An Organization counts by its id, never by its name.
    assert _read(f"{base}/{own_key}", organization) == AUDIO
    with pytest.raises(OwnStorageAudioRefused):
        _read(f"{base}/{other_key}", organization)
    # A name, an empty string, a number or another object names no
    # organization: refused, never read as if no organization had been given.
    for given in (organization.name, "", 7, SimpleNamespace(id=organization.id)):
        with pytest.raises(OwnStorageAudioRefused):
            _read(f"{base}/{own_key}", given)
    # No organization at all is a reader without one: read as before.
    assert _read(f"{base}/{other_key}", None) == AUDIO
    assert [c.args for c in reader.client.get_object.call_args_list] == [
        (BUCKET, own_key),
        (BUCKET, other_key),
    ]
    reader.download.assert_not_called()


@pytest.mark.parametrize(
    ("configured", "url"),
    [
        ("https://files.example.test", "https://files.example.test:443"),
        ("https://files.example.test:443", "https://files.example.test"),
        ("files.example.test", "http://files.example.test:80"),
        ("http://files.example.test:80/", "http://files.example.test"),
    ],
)
def test_a_schemes_default_port_is_the_same_as_none(endpoints, configured, url):
    endpoints(configured)
    own: str = f"{url}/{BUCKET}/{OWN_AUDIO_KEY}"
    assert is_own_storage_url(own, BUCKET)
    assert _agree(own) == OWN_AUDIO_KEY


def test_the_hosts_of_our_buckets_on_s3_and_gcs_stay_ours_on_any_port(endpoints):
    # Such a URL names our bucket wherever it points, so it is routed to the
    # storage client (and refused there when no key reads), never downloaded.
    endpoints("http://localhost:9005")
    for url in (
        f"https://{BUCKET}.s3.dualstack.us-east-1.amazonaws.com/{OWN_AUDIO_KEY}",
        f"https://{BUCKET}.s3.us-east-1.amazonaws.com:8443/{OWN_AUDIO_KEY}",
        f"https://storage.googleapis.com:8443/{BUCKET}/{OWN_AUDIO_KEY}",
    ):
        assert is_own_storage_url(url, BUCKET), url
        assert extract_object_key(url, BUCKET) is None, url
    regional: str = f"https://{BUCKET}.s3.us-east-1.amazonaws.com/{OWN_AUDIO_KEY}"
    assert _agree(regional) == OWN_AUDIO_KEY


# --------------------------------------------------------------------------- #
# MINIO_URL not set
# --------------------------------------------------------------------------- #
def test_with_minio_url_unset_urls_on_either_default_are_own_storage(
    endpoints, reader, monkeypatch
):
    # get_object_url falls back to localhost:9005; Falcon and the settings to
    # <APP_URL>:9005 outside a local run. URLs on either are ours.
    endpoints(settings_minio_url="http://app.example.test:9005")
    monkeypatch.setattr(storage_client, "STORAGE_BACKEND", "minio")
    generated: str = storage_client.get_object_url(BUCKET, OWN_AUDIO_KEY)
    assert generated == f"http://localhost:9005/{BUCKET}/{OWN_AUDIO_KEY}"
    falcon_base: str = public_base_url("http://app.example.test:9005")
    for base in ("http://localhost:9005", falcon_base):
        for key in (OWN_AUDIO_KEY, FALCON_KEY):
            url: str = f"{base}/{BUCKET}/{key}"
            assert is_own_storage_url(url, BUCKET), url
            assert _agree(url) == key, url

    # Gated, never routed to an HTTP download.
    assert _read(f"{falcon_base}/{BUCKET}/{OWN_AUDIO_KEY}") == AUDIO
    for base in ("http://localhost:9005", falcon_base):
        with pytest.raises(OwnStorageAudioRefused):
            _read(f"{base}/{BUCKET}/{FALCON_KEY}", None)
    reader.client.get_object.assert_called_once_with(BUCKET, OWN_AUDIO_KEY)
    reader.safe_get.assert_not_called()
    reader.download.assert_not_called()
