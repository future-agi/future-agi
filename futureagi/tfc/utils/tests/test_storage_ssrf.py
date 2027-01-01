"""SSRF guard on tfc.utils.storage's URL-download helpers (TH-5648 follow-up)."""

import io
import socket
import threading
from unittest.mock import MagicMock, Mock, patch

import httpcore
import httpx
import pytest
from PIL import Image

from tfc.utils.ssrf_guard import SsrfBlocked, SsrfResponse, assert_url_host_public
from tfc.utils.storage import (
    _ssrf_safe_get,
    audio_bytes_from_url_or_base64,
    convert_image_from_url_to_base64,
    download_audio_from_url,
    download_document_from_url,
    download_image_from_url,
    is_own_storage_url,
    upload_video_to_s3,
)

PROJECT = "11111111-1111-4111-8111-111111111111"
OTHER_PROJECT = "22222222-2222-4222-8222-222222222222"
ORG = "33333333-3333-4333-8333-333333333333"
OTHER_ORG = "44444444-4444-4444-8444-444444444444"
SAME_ORG_PROJECT = "55555555-5555-4555-8555-555555555555"
# An id no project has, such as a call id.
NOT_A_PROJECT = "66666666-6666-4666-8666-666666666666"
UPLOAD = "77777777-7777-4777-8777-777777777777"
OWN_AUDIO = "http://minio:9000/fi-content-dev/"
# The organization of each project the stubbed lookup knows.
PROJECT_ORGS: dict[str, str] = {
    PROJECT: ORG,
    SAME_ORG_PROJECT: ORG,
    OTHER_PROJECT: OTHER_ORG,
}


def _valid_png_bytes():
    buf = io.BytesIO()
    Image.new("RGB", (1, 1), color="red").save(buf, format="PNG")
    return buf.getvalue()


def _ok_response(body, content_type="image/png", url="https://example.com/x.png"):
    return SsrfResponse(200, {"Content-Type": content_type}, body, url)


def test_ssrf_safe_get_returns_response_from_safe_fetch():
    with patch(
        "tfc.utils.storage.safe_fetch",
        return_value=_ok_response(b"\x89PNG"),
    ):
        response = _ssrf_safe_get("https://example.com/x.png")
    assert response.status_code == 200
    assert response.content == b"\x89PNG"
    assert response.headers["Content-Type"] == "image/png"
    assert list(response.iter_content(chunk_size=2)) == [b"\x89P", b"NG"]


def test_ssrf_safe_get_converts_guard_rejection_to_request_exception():
    """Guard ValueError must surface as RequestException so retry loops catch it."""
    from requests.exceptions import RequestException

    with patch(
        "tfc.utils.storage.safe_fetch",
        side_effect=ValueError("URL host resolves to a private address."),
    ):
        with pytest.raises(RequestException):
            _ssrf_safe_get("http://169.254.169.254/")


@pytest.mark.parametrize(
    "url",
    [
        "http://169.254.169.254/latest/meta-data/",
        "http://127.0.0.1/secret",
        "http://10.0.0.5/internal",
        "http://100.64.0.1/cgnat",
    ],
)
def test_download_image_from_url_never_connects_to_blocked_target(url):
    with (
        patch("tfc.utils.ssrf_guard.urllib3.HTTPConnectionPool") as pool_cls,
        patch("tfc.utils.ssrf_guard.urllib3.HTTPSConnectionPool") as https_pool_cls,
    ):
        with pytest.raises(ValueError):
            download_image_from_url(url, max_retries=1)
        pool_cls.assert_not_called()
        https_pool_cls.assert_not_called()


def test_download_document_from_url_rejects_metadata_endpoint():
    with pytest.raises(ValueError):
        download_document_from_url(
            "http://169.254.169.254/latest/meta-data/", max_retries=1
        )


def test_download_audio_from_url_rejects_private_ip():
    with pytest.raises(ValueError):
        download_audio_from_url("http://10.0.0.5/audio.mp3", max_retries=1)


def test_upload_video_to_s3_rejects_private_ip():
    with pytest.raises(ValueError):
        upload_video_to_s3("http://169.254.169.254/video.mp4")


def test_download_image_from_url_success():
    body = _valid_png_bytes()
    with patch("tfc.utils.storage.safe_fetch", return_value=_ok_response(body)):
        out = download_image_from_url("https://example.com/x.png")
    assert out == body


def test_convert_image_from_url_to_base64_success():
    body = _valid_png_bytes()
    with patch("tfc.utils.storage.safe_fetch", return_value=_ok_response(body)):
        out = convert_image_from_url_to_base64("https://example.com/x.png")
    assert out.startswith("data:image/png;base64,")


def test_ssrf_safe_get_preserves_ssrf_blocked():
    """SsrfBlocked must NOT be wrapped as RequestException so retry loops can
    catch it specifically and fail fast (rather than burning ~30s of backoff
    on a permanently blocked URL).
    """
    with patch(
        "tfc.utils.storage.safe_fetch",
        side_effect=SsrfBlocked("private IP"),
    ):
        with pytest.raises(SsrfBlocked):
            _ssrf_safe_get("http://169.254.169.254/")


def test_download_image_from_url_fails_fast_on_ssrf_blocked():
    """The image retry loop must NOT sleep-and-retry on a permanent SSRF rejection."""
    with (
        patch(
            "tfc.utils.storage.safe_fetch",
            side_effect=SsrfBlocked("private IP"),
        ),
        patch("tfc.utils.storage.time.sleep") as mock_sleep,
    ):
        with pytest.raises(ValueError, match="ERROR_DOWNLOADING_IMAGE"):
            download_image_from_url("http://169.254.169.254/img.png", max_retries=5)
    mock_sleep.assert_not_called()


def test_download_document_from_url_fails_fast_on_ssrf_blocked():
    with (
        patch(
            "tfc.utils.storage.safe_fetch",
            side_effect=SsrfBlocked("private IP"),
        ),
        patch("tfc.utils.storage.time.sleep") as mock_sleep,
    ):
        with pytest.raises(ValueError, match="ERROR_DOWNLOADING_DOCUMENT"):
            download_document_from_url("http://169.254.169.254/x.pdf", max_retries=5)
    mock_sleep.assert_not_called()


def test_download_image_from_url_passes_explicit_max_bytes():
    """Regression: download_image_from_url must pass MAX_IMAGE_FILE_SIZE so it
    doesn't silently truncate at safe_fetch's 25 MiB default.
    """
    body = _valid_png_bytes()
    with patch(
        "tfc.utils.storage.safe_fetch",
        return_value=_ok_response(body),
    ) as mock_fetch:
        download_image_from_url("https://example.com/x.png")
    _, kwargs = mock_fetch.call_args
    from tfc.utils.storage import MAX_IMAGE_FILE_SIZE

    assert kwargs.get("max_bytes") == MAX_IMAGE_FILE_SIZE


def test_download_document_from_url_passes_explicit_max_bytes():
    with patch(
        "tfc.utils.storage.safe_fetch",
        return_value=SsrfResponse(
            200,
            {"Content-Type": "application/pdf"},
            b"%PDF-1.4\n%%EOF",
            "https://example.com/x.pdf",
        ),
    ) as mock_fetch:
        download_document_from_url("https://example.com/x.pdf")
    _, kwargs = mock_fetch.call_args
    from tfc.utils.storage import MAX_DOCUMENT_FILE_SIZE

    assert kwargs.get("max_bytes") == MAX_DOCUMENT_FILE_SIZE


class TestIsOwnStorageUrl:
    """is_own_storage_url must use hostname/path parsing, not substring, so an
    attacker-controlled URL that merely contains the bucket name cannot spoof
    the own-bucket skip.
    """

    def test_matches_s3_virtual_hosted_style_regional(self):
        assert is_own_storage_url(
            "https://fi-customer-data.s3.us-east-1.amazonaws.com/x", "fi-customer-data"
        )

    def test_matches_s3_virtual_hosted_style_no_region(self):
        assert is_own_storage_url(
            "https://fi-customer-data.s3.amazonaws.com/x", "fi-customer-data"
        )

    def test_matches_gcs_path_style(self):
        assert is_own_storage_url(
            "https://storage.googleapis.com/fi-customer-data/x", "fi-customer-data"
        )

    def test_rejects_attacker_subdomain_with_bucket_prefix(self):
        # THE substring bypass Rishav flagged: `<bucket>.attacker.com`
        # matches the old substring check but must NOT match now.
        assert not is_own_storage_url(
            "https://fi-customer-data.attacker.com/x", "fi-customer-data"
        )

    def test_rejects_attacker_path_containing_bucket(self):
        assert not is_own_storage_url(
            "https://evil.com/fi-customer-data/x", "fi-customer-data"
        )

    def test_rejects_bucket_lookalike_in_path(self):
        assert not is_own_storage_url(
            "https://storage.googleapis.com/fi-customer-data-fake/x",
            "fi-customer-data",
        )

    def test_rejects_non_http_scheme(self):
        assert not is_own_storage_url("file:///fi-customer-data/x", "fi-customer-data")

    def test_rejects_empty_bucket(self):
        assert not is_own_storage_url("https://example.com/x", "")

    def test_rejects_non_string_value(self):
        assert not is_own_storage_url(None, "fi-customer-data")
        assert not is_own_storage_url(123, "fi-customer-data")

    def test_rejects_amazonaws_lookalike_domain(self):
        # `fi-customer-data.s3.attacker-amazonaws.com` (parent is not
        # amazonaws.com) must not match.
        assert not is_own_storage_url(
            "https://fi-customer-data.s3.attacker-amazonaws.com/x",
            "fi-customer-data",
        )

    def test_matches_configured_internal_s3_endpoint(self):
        with patch.dict("os.environ", {"S3_ENDPOINT_URL": "http://minio:9000"}):
            assert is_own_storage_url(
                "http://minio:9000/fi-customer-data/calls/recording.mp3",
                "fi-customer-data",
            )

    @pytest.mark.parametrize(
        "minio_url",
        ["localhost:29005", "localhost:29005\n", "http://localhost:29005"],
    )
    def test_matches_a_minio_url_given_with_or_without_a_scheme(self, minio_url):
        with patch.dict("os.environ", {"MINIO_URL": minio_url}):
            assert is_own_storage_url(
                "http://localhost:29005/fi-customer-data/tempcust/a.mp3",
                "fi-customer-data",
            )
            assert not is_own_storage_url(
                "http://localhost.example.test:29005/fi-customer-data/a.mp3",
                "fi-customer-data",
            )

    def test_matches_the_s3_endpoint_setting(self):
        with patch.dict("os.environ", {"S3_ENDPOINT": "minio.example.test:9000"}):
            assert is_own_storage_url(
                "http://minio.example.test:9000/fi-customer-data/tempcust/a.mp3",
                "fi-customer-data",
            )

    def test_rejects_internal_endpoint_lookalike(self):
        with patch.dict("os.environ", {"S3_ENDPOINT_URL": "http://minio:9000"}):
            assert not is_own_storage_url(
                "http://minio.attacker.test/fi-customer-data/calls/recording.mp3",
                "fi-customer-data",
            )


def test_audio_from_own_storage_uses_client_instead_of_http_fetch():
    response = MagicMock()
    response.read.side_effect = [b"trusted-audio", b""]
    client = MagicMock()
    client.get_object.return_value = response
    key: str = "call-recordings/call-1/1700000000_recording.mp3"
    url: str = f"http://minio:9000/fi-content-dev/{key}"

    with (
        patch.dict("os.environ", {"S3_ENDPOINT_URL": "http://minio:9000"}),
        patch("tfc.utils.storage.UPLOAD_BUCKET_NAME", "fi-content-dev"),
        patch("tfc.utils.storage.get_storage_client", return_value=client),
        patch("tfc.utils.storage._ssrf_safe_get") as safe_get,
    ):
        result = audio_bytes_from_url_or_base64(
            url, min_duration_seconds=None, pad_silence=False
        )

    assert result == b"trusted-audio"
    client.get_object.assert_called_once_with("fi-content-dev", key)
    response.close.assert_called_once_with()
    response.release_conn.assert_called_once_with()
    safe_get.assert_not_called()


def test_audio_on_a_minio_url_without_a_scheme_is_read_with_the_client():
    # Generated and parsed on MINIO_URL as configured: routed the same way.
    response: MagicMock = MagicMock()
    response.read.side_effect = [b"trusted-audio", b""]
    client: MagicMock = MagicMock()
    client.get_object.return_value = response
    key: str = f"tempcust/{ORG}/recording.mp3"

    with (
        patch.dict("os.environ", {"MINIO_URL": "localhost:29005"}),
        patch("tfc.utils.storage.UPLOAD_BUCKET_NAME", "fi-content-dev"),
        patch("tfc.utils.storage.get_storage_client", return_value=client),
        patch("tfc.utils.storage._ssrf_safe_get") as safe_get,
        patch("tfc.utils.storage.download_audio_from_url") as download,
    ):
        result = audio_bytes_from_url_or_base64(
            f"http://localhost:29005/fi-content-dev/{key}",
            min_duration_seconds=None,
            pad_silence=False,
            organization_id=ORG,
        )

    assert result == b"trusted-audio"
    client.get_object.assert_called_once_with("fi-content-dev", key)
    safe_get.assert_not_called()
    download.assert_not_called()


@pytest.mark.parametrize(
    ("key", "organization_id"),
    [
        # The caller's own upload, audio and recordings, including a recording
        # under another project of the caller's organization.
        (f"tempcust/{ORG}/recording.mp3", ORG),
        (f"tempaudio/{ORG}/recording.mp3", ORG),
        (f"call-recordings/{PROJECT}/vapi/call-1/stereo.mp3", ORG),
        (f"call-recordings/{SAME_ORG_PROJECT}/vapi/call-1/stereo.mp3", ORG),
        (f"call-recordings/{PROJECT}/1700000000_stereo.mp3", ORG),
        # No organization given: a media key is read as before, whatever
        # owner it names.
        (f"tempcust/{OTHER_ORG}/recording.mp3", None),
        (f"call-recordings/{OTHER_PROJECT}/vapi/call-1/stereo.mp3", None),
        ("call-recordings/call-1/1700000000_recording.mp3", None),
    ],
)
def test_own_storage_audio_not_of_another_org_is_read(key, organization_id):
    response: MagicMock = MagicMock()
    response.read.side_effect = [b"trusted-audio", b""]
    client: MagicMock = MagicMock()
    client.get_object.return_value = response
    lookup: MagicMock = MagicMock(side_effect=PROJECT_ORGS.get)

    with (
        patch.dict("os.environ", {"S3_ENDPOINT_URL": "http://minio:9000"}),
        patch("tfc.utils.storage.UPLOAD_BUCKET_NAME", "fi-content-dev"),
        patch("tfc.utils.storage.get_storage_client", return_value=client),
        patch("tfc.utils.storage._organization_of_project", lookup),
        patch("tfc.utils.storage._ssrf_safe_get") as safe_get,
    ):
        result = audio_bytes_from_url_or_base64(
            f"{OWN_AUDIO}{key}",
            min_duration_seconds=None,
            pad_silence=False,
            organization_id=organization_id,
        )

    assert result == b"trusted-audio"
    client.get_object.assert_called_once_with("fi-content-dev", key)
    safe_get.assert_not_called()
    if organization_id is None:
        lookup.assert_not_called()


@pytest.mark.parametrize(
    ("key", "organization_id"),
    [
        # Another organization's upload or audio.
        (f"tempcust/{OTHER_ORG}/recording.mp3", ORG),
        (f"tempaudio/{OTHER_ORG}/recording.mp3", ORG),
        # A recording under a project of another organization, in each form.
        (f"call-recordings/{OTHER_PROJECT}/vapi/call-1/stereo.mp3", ORG),
        (f"call-recordings/{OTHER_PROJECT}/1700000000_stereo.mp3", ORG),
        # Keys that name no resolvable owner are refused when an organization is given.
        (f"tempcust/{UPLOAD}.mp3", ORG),
        (f"tempaudio/{UPLOAD}", ORG),
        (f"call-recordings/{NOT_A_PROJECT}/1700000000_stereo.mp3", ORG),
        ("call-recordings/unknown-project/vapi/call-1/recording.mp3", ORG),
        # The rehosted form names a project, and no project has this id.
        (f"call-recordings/{NOT_A_PROJECT}/vapi/call-1/stereo.mp3", ORG),
        # A key that does not parse, with and without an organization.
        (f"tempcust/{ORG}/recording.mp3?x=1", ORG),
        (f"tempcust/{ORG}/recording.mp3?x=1", None),
        # A key in no media namespace, with and without an organization.
        ("calls/recording.mp3", ORG),
        ("calls/recording.mp3", None),
        (f"harness-design-documents/{ORG}/{UPLOAD}.mp3", ORG),
        (f"harness-design-documents/{ORG}/{UPLOAD}.mp3", None),
    ],
)
@pytest.mark.parametrize("as_dict", [False, True])
def test_audio_of_another_org_is_refused_before_any_read(key, organization_id, as_dict):
    url: str = f"{OWN_AUDIO}{key}"
    with (
        patch.dict("os.environ", {"S3_ENDPOINT_URL": "http://minio:9000"}),
        patch("tfc.utils.storage.UPLOAD_BUCKET_NAME", "fi-content-dev"),
        patch("tfc.utils.storage._organization_of_project", PROJECT_ORGS.get),
        patch("tfc.utils.storage._organization_of_call", return_value=None),
        patch("tfc.utils.storage.get_storage_client") as get_client,
        patch("tfc.utils.storage._ssrf_safe_get") as safe_get,
        patch("tfc.utils.storage.download_audio_from_url") as download,
        pytest.raises(ValueError),
    ):
        audio_bytes_from_url_or_base64(
            {"url": url} if as_dict else url,
            min_duration_seconds=None,
            pad_silence=False,
            organization_id=organization_id,
        )

    get_client.assert_not_called()
    safe_get.assert_not_called()
    download.assert_not_called()


@pytest.mark.django_db
def test_a_deleted_project_of_another_org_still_names_that_org():
    from accounts.models import Organization
    from model_hub.models.ai_model import AIModel
    from tfc.utils.storage import own_storage_key_of_other_org
    from tracer.models.project import Project

    caller: Organization = Organization.objects.create(name="Synthetic reader org")
    other: Organization = Organization.objects.create(name="Synthetic owner org")
    project: Project = Project.with_simulation.create(
        name="synthetic-recordings",
        organization=other,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )
    Project.with_simulation.filter(id=project.id).update(deleted=True)

    for key in (
        f"call-recordings/{project.id}/vapi/call-1/stereo.mp3",
        f"call-recordings/{project.id}/1700000000_stereo.mp3",
    ):
        assert own_storage_key_of_other_org(key, caller.id), key
        assert not own_storage_key_of_other_org(key, other.id), key
    call_key: str = f"call-recordings/{NOT_A_PROJECT}/1700000000_stereo.mp3"
    assert not own_storage_key_of_other_org(call_key, caller.id)


def test_audio_from_untrusted_private_url_still_uses_ssrf_guard():
    with patch("tfc.utils.storage._ssrf_safe_get", side_effect=SsrfBlocked("private")):
        with pytest.raises(ValueError):
            audio_bytes_from_url_or_base64(
                "http://10.0.0.5/audio.mp3",
                min_duration_seconds=None,
                pad_silence=False,
            )


# ---------------------------------------------------------------------------
# assert_url_host_public — pre-flight guard reused by the async recording rehost
# (simulate.temporal.utils.async_storage). Provider recording URLs come back
# inside an API response, so the converter validates the host before fetching.
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "url",
    [
        "http://169.254.169.254/latest/meta-data/",  # cloud metadata
        "http://127.0.0.1/secret",  # loopback
        "http://10.0.0.5/internal",  # private
        "http://100.64.0.1/cgnat",  # carrier-grade NAT
        "http://[::1]/x",  # ipv6 loopback
    ],
)
def test_assert_url_host_public_blocks_private_and_metadata(url):
    with pytest.raises(SsrfBlocked):
        assert_url_host_public(url)


def test_assert_url_host_public_rejects_non_http_scheme():
    with pytest.raises(SsrfBlocked):
        assert_url_host_public("ftp://example.com/x")


def test_assert_url_host_public_rejects_missing_host():
    with pytest.raises(SsrfBlocked):
        assert_url_host_public("http:///nohost")


def test_assert_url_host_public_allows_public_ip_literal():
    # 8.8.8.8 is public; getaddrinfo on a literal doesn't hit DNS, so this stays
    # hermetic while proving a legit provider host is not rejected.
    assert_url_host_public("https://8.8.8.8/recording.mp3")  # no raise


def test_assert_url_host_public_allows_public_hostname():
    # A normal provider hostname (e.g. a CDN) must pass. Mock the resolver so the
    # test stays hermetic — no real DNS — while proving hostnames, not just IP
    # literals, go through the guard.
    with patch(
        "tfc.utils.ssrf_guard.socket.getaddrinfo",
        return_value=[(2, 1, 6, "", ("93.184.216.34", 0))],
    ) as mock_resolve:
        assert_url_host_public("https://recordings.example.com/rec.mp3")  # no raise
    assert mock_resolve.call_args.args[0] == "recordings.example.com"


def test_assert_url_host_public_blocks_hostname_resolving_to_private():
    # The real SSRF threat: a public-looking hostname that resolves to an
    # internal address. The guard must reject on the RESOLVED IP, not the name.
    with patch(
        "tfc.utils.ssrf_guard.socket.getaddrinfo",
        return_value=[(2, 1, 6, "", ("10.0.0.5", 0))],
    ):
        with pytest.raises(SsrfBlocked):
            assert_url_host_public("https://totally-legit.example.com/rec.mp3")


async def test_recording_rehost_blocks_ssrf_url_and_fails_open():
    """The converter must not fetch a recording URL that points at an internal
    host: it blocks before the download and fails open to the original URL with
    0 bytes (nothing rehosted, nothing metered), never calling the downloader."""
    from simulate.temporal.utils import async_storage

    blocked = "http://169.254.169.254/latest/meta-data/"
    with (
        patch(
            "simulate.temporal.utils.rehost_admission.require_recording_rehost_admission"
        ),
        patch.object(async_storage, "_existing_rehosted_audio", return_value=None),
        patch.object(async_storage, "download_audio_from_url_async") as mock_dl,
    ):
        s3_url, size = await async_storage.convert_audio_url_to_s3_async_with_size(
            "call-1", blocked, "recording", provider="bland"
        )

    assert s3_url == blocked
    assert size == 0
    mock_dl.assert_not_called()


# ---------------------------------------------------------------------------
# The recording rehost's download connects to the address checked as the
# connection is made, never through a proxy from the environment.
# ---------------------------------------------------------------------------
class _Connected(Exception):
    """Raised by the stand-in network backend once a connection is attempted."""


def _resolving(*addresses):
    """A getaddrinfo that answers each lookup with the next address, then the
    last one."""
    answers = iter(addresses)

    def resolve(host, *_args, **_kwargs):
        return [(2, 1, 6, "", (next(answers, addresses[-1]), 0))]

    return resolve


@pytest.fixture
def connections(monkeypatch):
    seen = []

    async def connect_tcp(self, host, port, **kwargs):
        seen.append((host, port))
        raise _Connected(host)

    monkeypatch.setattr(httpcore.AnyIOBackend, "connect_tcp", connect_tcp)
    return seen


async def test_recording_rehost_connects_to_the_checked_address_without_a_proxy(
    monkeypatch, connections
):
    """The check before the download and the check as it connects both see a
    public address: the connection goes to that address, whatever the name
    answers next, and never to a proxy from the environment."""
    from simulate.temporal.utils import async_storage

    monkeypatch.setenv("HTTPS_PROXY", "http://10.0.0.1:3128")
    monkeypatch.setenv("ALL_PROXY", "http://10.0.0.1:3128")
    url = "https://recordings.example.com/rec.mp3"
    with (
        patch(
            "simulate.temporal.utils.rehost_admission.require_recording_rehost_admission"
        ),
        patch(
            "tfc.utils.ssrf_guard.socket.getaddrinfo",
            _resolving("93.184.216.34", "93.184.216.34", "10.0.0.5"),
        ),
        patch.object(async_storage, "_existing_rehosted_audio", return_value=None),
    ):
        s3_url, size = await async_storage.convert_audio_url_to_s3_async_with_size(
            "call-1", url, "recording", provider="bland"
        )

    assert connections == [("93.184.216.34", 443)]
    assert (s3_url, size) == (url, 0)


def _dns_queries(resolve):
    queries = []
    for lookup in resolve.call_args_list:
        host, port = lookup.args[:2]
        queries.append((host.decode() if isinstance(host, bytes) else host, port))
    return queries


def _public_answer(*addresses):
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 0)) for ip in addresses]


def _response_stream(raw):
    stream = Mock(spec=httpcore.AsyncNetworkStream)
    stream.start_tls.return_value = stream
    stream.get_extra_info.return_value = None
    stream.read.side_effect = [raw, b""]
    return stream


def _audio_stream():
    return _response_stream(b"HTTP/1.1 200 OK\r\nContent-Length: 5\r\n\r\naudio")


async def _authenticated_recording(timeout=5):
    from simulate.temporal.utils.async_storage import download_audio_from_url_async

    return await download_audio_from_url_async(
        None,
        max_retries=1,
        timeout=timeout,
        provider="vapi",
        api_key="k",
        call_id="c",
        artifact_type="stereo-recording",
        pinned=True,
    )


@pytest.mark.parametrize("authenticated", [False, True])
async def test_pinned_recording_retries_dns_then_connects_to_the_checked_address(
    authenticated, connections
):
    from simulate.temporal.utils.async_storage import download_audio_from_url_async

    if authenticated:
        host = "api.vapi.ai"
        url = None
        auth = {
            "provider": "vapi",
            "api_key": "k",
            "call_id": "c",
            "artifact_type": "stereo-recording",
        }
    else:
        host = "recordings.example.com"
        url = f"https://{host}/rec.mp3"
        auth = {}

    with (
        patch(
            "tfc.utils.ssrf_guard.socket.getaddrinfo",
            side_effect=[
                socket.gaierror(socket.EAI_AGAIN, "Try again"),
                [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))],
            ],
        ) as resolve,
        patch("asyncio.sleep"),
        pytest.raises(_Connected),
    ):
        await download_audio_from_url_async(url, max_retries=2, pinned=True, **auth)

    assert _dns_queries(resolve) == [(host, None)] * 2
    assert connections == [("93.184.216.34", 443)]


async def test_authenticated_recording_times_out_while_dns_is_pending(connections):
    release = threading.Event()

    def answer(*args, **kwargs):
        assert release.wait(5), "Download did not finish while the lookup was pending"
        return _public_answer("93.184.216.34")

    try:
        with (
            patch("socket.getaddrinfo", side_effect=answer) as resolve,
            pytest.raises(httpx.ConnectTimeout),
        ):
            await _authenticated_recording(timeout=0.5)
    finally:
        release.set()
    assert _dns_queries(resolve) == [("api.vapi.ai", None)]
    assert connections == []


async def test_authenticated_recording_tries_the_next_checked_address():
    first, second = "93.184.216.34", "93.184.216.35"
    stream = _audio_stream()
    with (
        patch("socket.getaddrinfo", return_value=_public_answer(first, second)) as dns,
        patch.object(
            httpcore.AnyIOBackend,
            "connect_tcp",
            side_effect=[httpcore.ConnectError("Connection refused"), stream],
        ) as connect,
    ):
        audio = await _authenticated_recording(timeout=5)

    assert _dns_queries(dns) == [("api.vapi.ai", None)]
    assert [attempt.args for attempt in connect.await_args_list] == [
        (first, 443),
        (second, 443),
    ]
    budgets = [attempt.kwargs["timeout"] for attempt in connect.await_args_list]
    assert 0 < budgets[1] <= budgets[0] < 5
    assert stream.start_tls.await_args.kwargs["server_hostname"] == "api.vapi.ai"
    assert audio == b"audio"


async def test_authenticated_recording_follows_a_checked_redirect():
    origin, cdn = "93.184.216.34", "93.184.216.35"
    redirect = _response_stream(
        b"HTTP/1.1 302 Found\r\nLocation: https://cdn.example.com/rec.mp3\r\n"
        b"Content-Length: 0\r\n\r\n"
    )
    with (
        patch(
            "socket.getaddrinfo",
            side_effect=[_public_answer(origin), _public_answer(cdn)],
        ) as dns,
        patch.object(
            httpcore.AnyIOBackend,
            "connect_tcp",
            side_effect=[redirect, _audio_stream()],
        ) as connect,
    ):
        audio = await _authenticated_recording()

    assert _dns_queries(dns) == [("api.vapi.ai", None), ("cdn.example.com", None)]
    assert [attempt.args for attempt in connect.await_args_list] == [
        (origin, 443),
        (cdn, 443),
    ]
    assert audio == b"audio"


async def test_recording_rehost_uploads_audio_after_dns_recovers():
    from simulate.temporal.utils import async_storage

    host = "recordings.example.com"
    stored = "https://storage.example.com/rec.wav"
    with (
        patch(
            "simulate.temporal.utils.rehost_admission.require_recording_rehost_admission"
        ),
        patch.object(async_storage, "_existing_rehosted_audio", return_value=None),
        patch(
            "socket.getaddrinfo",
            side_effect=[
                _public_answer("93.184.216.34"),
                socket.gaierror(socket.EAI_AGAIN, "Try again"),
                _public_answer("93.184.216.35"),
            ],
        ) as dns,
        patch.object(
            httpcore.AnyIOBackend, "connect_tcp", return_value=_audio_stream()
        ) as connect,
        patch("asyncio.sleep"),
        patch(
            "tfc.utils.storage_client._storage_endpoint_addresses",
            return_value=set(),
        ),
        patch("tfc.utils.storage.detect_audio_format", return_value="wav"),
        patch("tfc.utils.storage.upload_audio_to_s3", return_value=stored) as upload,
    ):
        result = await async_storage._convert_audio_url_to_s3_async_with_size(
            "c", f"https://{host}/rec", provider="bland", project_id="p"
        )

    assert _dns_queries(dns) == [(host, None)] * 3
    connect.assert_awaited_once()
    assert connect.await_args.args == ("93.184.216.35", 443)
    upload.assert_called_once_with(
        {"bytes": b"audio"}, object_key="call-recordings/p/bland/c/audio.wav"
    )
    assert result == (stored, len(b"audio"))


async def test_recording_rehost_refuses_an_address_that_turns_private(connections):
    """A name that answers a public address at the check before the download and
    a private one as the download connects is refused: nothing is connected to,
    and the original URL is kept with 0 bytes."""
    from simulate.temporal.utils import async_storage

    url = "https://recordings.example.com/rec.mp3"
    with (
        patch(
            "simulate.temporal.utils.rehost_admission.require_recording_rehost_admission"
        ),
        patch(
            "tfc.utils.ssrf_guard.socket.getaddrinfo",
            side_effect=_resolving("93.184.216.34", "10.0.0.5"),
        ) as resolve,
        patch.object(async_storage, "_existing_rehosted_audio", return_value=None),
    ):
        s3_url, size = await async_storage.convert_audio_url_to_s3_async_with_size(
            "call-1", url, "recording", provider="bland"
        )

    assert resolve.call_count == 2  # One preflight check and one download attempt.
    assert connections == []
    assert (s3_url, size) == (url, 0)
