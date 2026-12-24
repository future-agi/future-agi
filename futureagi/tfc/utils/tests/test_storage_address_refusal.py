"""Downloads made on a URL's say-so never reach our storage's own address.

The audio readers and the Insights external getter route a URL by its
spelling (``on_own_storage_host``); whatever spelling that misses (another
name, an IP literal, an IPv4-mapped address) is still refused when the host
resolves to an address and port a storage endpoint listens on. Redirects are
followed one hop at a time with the same checks, and the storage client's own
pool follows none. Every other audio download is refused there too; only the
usage helper's download of the URL its own upload returned is not, nor the
duration probe's download of a recording whose key names nobody. The duration
probe reads any other object in our bucket by key, with no HTTP. Hosts,
addresses and bytes are synthetic; nothing leaves the process.
"""

import base64
import ipaddress
import socket
import threading
from collections.abc import Iterator
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, call, patch

import pytest
import urllib3

from tfc.utils import storage, storage_client
from tfc.utils.ssrf_guard import SsrfBlocked, SsrfResponse, safe_fetch
from tfc.utils.storage import OwnStorageAudioRefused, audio_bytes_from_url_or_base64

BUCKET = "fi-content-dev"
ORG = "33333333-3333-4333-8333-333333333333"
OTHER_ORG = "44444444-4444-4444-8444-444444444444"
UPLOAD = "9e9e9e9e-9e9e-4e9e-8e9e-9e9e9e9e9e9e"
AUDIO = b"synthetic-audio"
# The storage host and another name for its address; a host elsewhere.
STORAGE_ADDRESS = "93.184.216.34"
ADDRESSES: dict[str, str] = {
    "files.example.test": STORAGE_ADDRESS,
    "cdn.example.test": STORAGE_ADDRESS,
    "elsewhere.example.test": "8.8.8.8",
    # Recording hosts of a voice provider: one answered with the storage
    # address, one elsewhere.
    "recordings.vapi.ai": STORAGE_ADDRESS,
    "storage.vapi.ai": "8.8.8.8",
    # Our bucket on hosted S3.
    f"{BUCKET}.s3.us-east-1.amazonaws.com": "8.8.4.4",
}
OTHER_KEY = f"tempcust/{OTHER_ORG}/{UPLOAD}.wav"


def _answer(host: str, *args, **kwargs) -> list[tuple]:
    """getaddrinfo for the hosts above and for IP literals; nothing else
    resolves."""
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        if host not in ADDRESSES:
            raise socket.gaierror("synthetic: unknown host") from None
        address = ipaddress.ip_address(ADDRESSES[host])
    if address.version == 6:
        return [(socket.AF_INET6, socket.SOCK_STREAM, 6, "", (str(address), 0, 0, 0))]
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (str(address), 0))]


def _upstream(status: int, body: bytes = b"", headers: dict | None = None) -> Mock:
    """A urllib3-like response from the pinned connection pool."""
    response: Mock = Mock()
    response.status = status
    response.headers = urllib3.HTTPHeaderDict(headers or {})
    response.stream.return_value = iter([body] if body else [])
    return response


@pytest.fixture
def network(monkeypatch) -> Iterator[SimpleNamespace]:
    """MINIO_URL is https://files.example.test; every lookup is answered by
    _answer, every connection by a fake pool that serves AUDIO."""
    for name in ("S3_ENDPOINT", "S3_ENDPOINT_URL", "S3_SECURE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("MINIO_URL", "https://files.example.test")
    monkeypatch.setattr("tfc.settings.settings.MINIO_URL", "https://files.example.test")
    client: MagicMock = MagicMock()
    with (
        patch("tfc.utils.ssrf_guard.socket.getaddrinfo", side_effect=_answer),
        patch("tfc.utils.ssrf_guard._open_pinned_pool") as open_pool,
        patch("tfc.utils.storage.UPLOAD_BUCKET_NAME", BUCKET),
        patch("tfc.utils.storage.get_storage_client", return_value=client),
        patch("tfc.utils.storage.time.sleep"),
        patch(
            "tfc.utils.storage._organization_exists",
            side_effect={ORG, OTHER_ORG}.__contains__,
        ),
    ):
        open_pool.return_value.request.side_effect = lambda *a, **k: _upstream(
            200, AUDIO, {"Content-Type": "audio/wav"}
        )
        yield SimpleNamespace(open_pool=open_pool, client=client)


def _read(url: str) -> bytes:
    return audio_bytes_from_url_or_base64(
        url, min_duration_seconds=None, pad_silence=False, organization_id=ORG
    )


@pytest.mark.parametrize(
    "url",
    [
        # Another name for the storage host's address, an IP literal, and the
        # same address written as an IPv4-mapped IPv6 literal.
        f"https://cdn.example.test/{BUCKET}/{OTHER_KEY}",
        f"https://{STORAGE_ADDRESS}/{BUCKET}/{OTHER_KEY}",
        f"https://[::ffff:{STORAGE_ADDRESS}]/{BUCKET}/{OTHER_KEY}",
        f"https://cdn.example.test:443/recordings/{UPLOAD}.wav",
    ],
)
def test_a_url_reaching_the_storage_address_is_not_downloaded(network, url):
    with pytest.raises(ValueError, match="refused address"):
        _read(url)
    network.open_pool.assert_not_called()
    network.client.get_object.assert_not_called()


@pytest.mark.parametrize(
    "url",
    [
        # The same address on a port no storage endpoint listens on, and a
        # host elsewhere: downloaded as before.
        f"https://cdn.example.test:8443/recordings/{UPLOAD}.wav",
        f"https://elsewhere.example.test/recordings/{UPLOAD}.wav",
    ],
)
def test_other_addresses_and_ports_are_downloaded(network, url):
    assert _read(url) == AUDIO
    network.open_pool.assert_called_once()
    network.client.get_object.assert_not_called()


def test_the_insights_getter_refuses_the_storage_address(network):
    evidence = pytest.importorskip("ee.agenthub.insights.evidence")

    getter = evidence._default_external_getter()
    with pytest.raises(SsrfBlocked):
        getter("https://cdn.example.test/chart.png", max_bytes=1024, timeout=5)
    network.open_pool.assert_not_called()
    response = getter(
        "https://cdn.example.test:8443/chart.png", max_bytes=64, timeout=5
    )
    assert response.status_code == 200
    network.open_pool.assert_called_once()


@pytest.mark.parametrize(
    "url",
    [
        f"http://{STORAGE_ADDRESS}:0/a.wav",
        f"http://{STORAGE_ADDRESS}:65536/a.wav",
        f"http://{STORAGE_ADDRESS}:x/a.wav",
    ],
)
def test_the_fetch_refuses_a_port_that_is_not_one(network, url):
    # Port 0 is not "no port": a client would connect to the default one.
    with pytest.raises(SsrfBlocked, match="port is not valid"):
        safe_fetch(url, method="GET")
    network.open_pool.assert_not_called()


# --------------------------------------------------------------------------- #
# Redirects on the audio readers' path
# --------------------------------------------------------------------------- #
START = f"https://elsewhere.example.test/recordings/{UPLOAD}.wav"


def _redirect(location: str) -> SsrfResponse:
    return SsrfResponse(302, {"Location": location}, b"", START)


@pytest.mark.parametrize(
    "location",
    [
        f"https://files.example.test/{BUCKET}/{OTHER_KEY}",
        f"https://files.example.test/{BUCKET}/tempcust/{ORG}/{UPLOAD}.wav",
        f"https://files.example.test/x/../{BUCKET}/{OTHER_KEY}",
    ],
)
def test_a_redirect_into_our_bucket_is_not_followed(network, location):
    with patch(
        "tfc.utils.storage._ssrf_safe_get", return_value=_redirect(location)
    ) as safe_get:
        with pytest.raises(OwnStorageAudioRefused):
            _read(START)
    assert [c.args[0] for c in safe_get.call_args_list] == [START]
    network.client.get_object.assert_not_called()


@pytest.mark.parametrize(
    "bad_location",
    [
        "http://elsewhere.example.test:0/next.wav",
        "http://elsewhere.example.test:99999/next.wav",
        "http://elsewhere.example.test:notaport/next.wav",
    ],
)
def test_redirect_second_hop_invalid_port_is_refused(network, bad_location):
    network.open_pool.return_value.request.side_effect = [
        _upstream(302, b"", {"Location": bad_location}),
    ]
    with pytest.raises(ValueError):
        _read(START)
    assert network.open_pool.call_count == 1
    network.client.get_object.assert_not_called()


def test_a_redirect_elsewhere_is_followed_with_the_same_checks(network):
    elsewhere: str = "https://elsewhere.example.test/moved.wav"
    answers: list[SsrfResponse] = [
        _redirect("/moved.wav"),
        SsrfResponse(200, {"Content-Type": "audio/wav"}, AUDIO, elsewhere),
    ]
    with patch("tfc.utils.storage._ssrf_safe_get", side_effect=answers) as safe_get:
        assert _read(START) == AUDIO
    assert [c.args[0] for c in safe_get.call_args_list] == [START, elsewhere]
    for made in safe_get.call_args_list:
        assert made.kwargs["follow_redirects"] is False
        assert made.kwargs["refuse_storage"] is True


def test_redirects_stop_after_a_few_hops(network):
    loop: SsrfResponse = _redirect("https://elsewhere.example.test/again.wav")
    with patch("tfc.utils.storage._ssrf_safe_get", return_value=loop) as safe_get:
        with pytest.raises(ValueError, match="Max retries exceeded"):
            _read(START)
    # Six requests per attempt (the URL and five hops), five attempts.
    assert safe_get.call_count == 30


def test_the_storage_client_pool_follows_no_redirect(monkeypatch):
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)
    pool: urllib3.PoolManager = storage_client.storage_http_client()
    url: str = f"https://files.example.test/{BUCKET}/{OTHER_KEY}"
    with patch.object(urllib3.PoolManager, "urlopen") as urlopen:
        pool.urlopen("GET", url)
        pool.urlopen("GET", url, redirect=True)
    assert [c.kwargs["redirect"] for c in urlopen.call_args_list] == [False, False]


# --------------------------------------------------------------------------- #
# Every other audio download: refused on the storage address by default
# --------------------------------------------------------------------------- #
# Another name for the storage address, on the port its endpoint listens on
# (443), and a host elsewhere.
ON_STORAGE = f"https://cdn.example.test/recordings/{UPLOAD}.wav"
ELSEWHERE = f"https://elsewhere.example.test/recordings/{UPLOAD}.wav"


def test_an_eval_audio_input_on_the_storage_address_is_refused(network):
    from agentic_eval.core.llm.llm import LLM

    # The URL branch of _process_audio_input reads nothing from the instance.
    with pytest.raises(ValueError, match="refused address"):
        LLM._process_audio_input(Mock(), ON_STORAGE)
    network.open_pool.assert_not_called()
    assert LLM._process_audio_input(Mock(), ELSEWHERE) == AUDIO
    network.open_pool.assert_called_once()


def test_a_protect_audio_input_on_the_storage_address_is_refused(network):
    protect = pytest.importorskip("ee.prompts.protect_prompts")

    def build(url: str) -> list[dict]:
        return protect.build_mm_messages_for_protect(
            metric="toxicity", input_type="audio", input_value=url
        )

    with pytest.raises(ValueError, match="refused address"):
        build(ON_STORAGE)
    network.open_pool.assert_not_called()
    blocks: list[dict] = build(ELSEWHERE)[0]["content"]
    assert [b for b in blocks if b["type"] == "input_audio"] == [
        {
            "type": "input_audio",
            "input_audio": {
                "data": base64.b64encode(AUDIO).decode("ascii"),
                "format": "mp3",
            },
        }
    ]
    network.open_pool.assert_called_once()


def test_the_usage_helper_opts_out_only_for_its_own_upload_url(network):
    """process_audio downloads the URL upload_audio_to_s3 returns with the
    opt-out, since that URL is the return value of our own upload. No other
    value reaches that download, with or without it."""
    usage = pytest.importorskip("ee.usage.utils.usage_entries")
    uploaded: str = f"https://files.example.test/{BUCKET}/tempcust/{ORG}/{UPLOAD}.wav"
    container: MagicMock = MagicMock()
    container.__enter__.return_value.duration = 2_000_000
    with (
        patch.object(usage, "upload_audio_to_s3", return_value=uploaded) as upload,
        patch.object(usage, "download_audio_from_url", return_value=AUDIO) as download,
        patch.object(usage, "av", MagicMock()) as av,
    ):
        av.open.return_value = container
        assert usage.process_audio("c3ludGhldGlj") == 2.0
        upload.assert_called_once_with("c3ludGhldGlj")
        download.assert_called_once_with(uploaded, allow_storage_address=True)
        # Bytes are read as they are; a URL value takes the guarded fetch
        # (the tests below). Neither reaches the download.
        assert usage.process_audio(AUDIO) == 2.0
        assert usage.process_audio(ELSEWHERE) == 2.0
    upload.assert_called_once()
    assert download.call_args_list == [call(uploaded, allow_storage_address=True)]


def test_the_usage_helper_opens_a_url_value_as_bytes_fetched_through_the_guard(
    network,
):
    """A URL value is fetched with the URL guard (pinned address, a bounded
    body, storage endpoint addresses refused) and PyAV gets the bytes. PyAV is
    never handed the URL, so FFmpeg never resolves or follows it."""
    usage = pytest.importorskip("ee.usage.utils.usage_entries")
    container: MagicMock = MagicMock()
    container.__enter__.return_value.duration = 3_000_000
    with (
        patch.object(usage, "safe_fetch", wraps=safe_fetch) as fetch,
        patch.object(usage, "av", MagicMock()) as av,
    ):
        av.open.return_value = container
        assert usage.process_audio(ELSEWHERE) == 3.0
    (source,) = av.open.call_args.args
    assert not isinstance(source, str)
    assert source.getvalue() == AUDIO
    fetch.assert_called_once_with(
        ELSEWHERE,
        method="GET",
        timeout=usage._AUDIO_URL_TIMEOUT_SECONDS,
        max_bytes=storage.MAX_AUDIO_FILE_SIZE,
        refuse_address=storage_client.storage_endpoint_address,
    )
    network.open_pool.assert_called_once()


@pytest.mark.parametrize(
    "url",
    [
        "http://169.254.169.254/latest/meta-data/",
        "http://10.0.0.7/recording.wav",
        "http://127.0.0.1:9000/recording.wav",
        ON_STORAGE,
    ],
)
def test_the_usage_helper_turns_away_a_private_metadata_or_storage_url(network, url):
    """A URL value on a private, loopback or metadata address, or on a storage
    endpoint's address, is refused before any connection, and PyAV never
    sees it."""
    usage = pytest.importorskip("ee.usage.utils.usage_entries")
    with patch.object(usage, "av", MagicMock()) as av:
        with pytest.raises(SsrfBlocked):
            usage.process_audio(url)
        av.open.assert_not_called()
    network.open_pool.assert_not_called()


def test_the_usage_helper_reads_an_object_of_its_own_org_by_key(network):
    """A URL into our own bucket (self-hosted MinIO) is read by key for the
    request's organization, never over HTTP, and PyAV gets the bytes. Another
    organization's key, or no organization, is refused before any read."""
    usage = pytest.importorskip("ee.usage.utils.usage_entries")
    key: str = f"tempcust/{ORG}/{UPLOAD}.wav"
    own: str = f"https://files.example.test/{BUCKET}/{key}"
    other: str = f"https://files.example.test/{BUCKET}/{OTHER_KEY}"
    network.client.get_object.return_value.read.side_effect = [AUDIO, b""]
    container: MagicMock = MagicMock()
    container.__enter__.return_value.duration = 4_000_000
    with patch.object(usage, "av", MagicMock()) as av:
        av.open.return_value = container
        assert usage.process_audio(own, organization_id=ORG) == 4.0
        (source,) = av.open.call_args.args
        assert source.getvalue() == AUDIO
        av.open.reset_mock()
        for url, organization in ((other, ORG), (own, None)):
            with pytest.raises(OwnStorageAudioRefused):
                usage.process_audio(url, organization_id=organization)
        av.open.assert_not_called()
    network.client.get_object.assert_called_once_with(BUCKET, key)
    network.open_pool.assert_not_called()


def test_a_dataset_audio_conversion_reads_only_its_datasets_org(network):
    """Converting a dataset cell to audio reads a URL into our own bucket by
    key only when the key belongs to the dataset's organization."""
    from model_hub.views.develop_dataset import DatatypeConverter

    converter = DatatypeConverter("audio", dataset_id=UPLOAD)
    key: str = f"tempcust/{ORG}/{UPLOAD}.wav"

    def cell(object_key: str) -> SimpleNamespace:
        return SimpleNamespace(
            value=f"https://files.example.test/{BUCKET}/{object_key}",
            column_metadata={},
            dataset=SimpleNamespace(organization_id=ORG),
        )

    network.client.get_object.return_value.read.side_effect = [AUDIO, b""]
    with (
        patch("model_hub.views.develop_dataset.validate_file_url"),
        patch("tfc.utils.storage.get_audio_duration", return_value=2.5),
    ):
        own = cell(key)
        assert converter._convert_cell_to_audio(own) == (own.value, {})
        with pytest.raises(ValueError, match="Failed to upload audio"):
            converter._convert_cell_to_audio(cell(OTHER_KEY))
    network.client.get_object.assert_called_once_with(BUCKET, key)
    network.open_pool.assert_not_called()
    network.client.put_object.assert_not_called()


def test_the_usage_helper_refuses_an_upper_case_url_on_the_storage_address(network):
    """A caller value in an upper-case scheme misses process_audio's URL check
    and comes back from the upload unchanged: it is downloaded without the
    opt-out, so the storage endpoint's address is refused."""
    usage = pytest.importorskip("ee.usage.utils.usage_entries")
    value: str = f"HTTPS://files.example.test/{BUCKET}/tempcust/{ORG}/{UPLOAD}.wav"
    real = storage.download_audio_from_url
    with (
        patch.object(usage, "upload_audio_to_s3", return_value=value),
        patch.object(usage, "download_audio_from_url", wraps=real) as download,
        patch.object(usage, "av", MagicMock()) as av,
    ):
        with pytest.raises(ValueError, match="refused address"):
            usage.process_audio(value)
        av.open.assert_not_called()
    assert download.call_args_list == [call(value, allow_storage_address=False)]
    network.open_pool.assert_not_called()


def test_a_voice_recording_url_on_the_storage_address_is_not_copied(network):
    vapi = pytest.importorskip("ee.voice.services.vapi_service")
    voice = pytest.importorskip("ee.voice.services.types.voice")
    environment: dict[str, str] = {
        "VAPI_API_KEY": "synthetic-key",
        "VAPI_API_BASE_URL": "https://api.vapi.ai",
    }
    with patch.dict("os.environ", environment):
        service = vapi.VapiService(api_key="synthetic-key")
    copied: str = f"https://files.example.test/{BUCKET}/call-recordings/x.mp3"

    def persist(url: str) -> str:
        # A url_type with no artifact type skips the authenticated download.
        return service.persist_audio_to_s3(
            voice.PersistAudioInput(
                audio_url=url, url_type="nonsense_type", call_id="cid"
            )
        )

    refused: str = "https://recordings.vapi.ai/recording.wav"
    fetched: str = "https://storage.vapi.ai/recording.wav"
    with patch.object(vapi, "upload_audio_to_s3", return_value=copied) as upload:
        # The refusal is logged and the provider's URL kept, as on any error.
        assert persist(refused) == refused
        network.open_pool.assert_not_called()
        upload.assert_not_called()
        assert persist(fetched) == copied
    network.open_pool.assert_called_once()
    assert upload.call_args.args[0] == {"bytes": AUDIO}


@pytest.mark.parametrize("name", ["upload_audio_to_s3_duration", "upload_audio_to_s3"])
def test_the_upload_helpers_refuse_a_url_on_the_storage_address(network, name):
    # Neither URL names our bucket, so both are downloaded as external files.
    with pytest.raises(ValueError):
        getattr(storage, name)(ON_STORAGE)
    network.open_pool.assert_not_called()
    network.client.put_object.assert_not_called()


def test_open_audio_from_url_refuses_the_storage_address(network):
    # librosa is stubbed: the refusal comes before it is used. The helper
    # answers None on any error.
    with patch("tfc.utils.lazy_extras.load_extra"):
        assert storage.open_audio_from_url(ON_STORAGE) is None
    network.open_pool.assert_not_called()


def test_the_duration_probe_reads_our_own_object_by_key(network):
    key: str = f"tempcust/{ORG}/{UPLOAD}.wav"
    own: str = f"https://files.example.test/{BUCKET}/{key}"
    network.client.get_object.return_value.read.side_effect = [AUDIO, b""]
    with patch("tfc.utils.storage.get_audio_duration", return_value=2.5) as measure:
        assert storage.upload_audio_to_s3_duration(own, org_id=ORG) == (own, 2.5)
    measure.assert_called_once_with(AUDIO)
    network.client.get_object.assert_called_once_with(BUCKET, key)
    network.open_pool.assert_not_called()
    network.client.put_object.assert_not_called()
    # A key naming another organization is not read.
    other: str = f"https://files.example.test/{BUCKET}/{OTHER_KEY}"
    with pytest.raises(OwnStorageAudioRefused):
        storage.upload_audio_to_s3_duration(other, org_id=ORG)
    network.client.get_object.assert_called_once()
    network.open_pool.assert_not_called()
    # Any download of the same URL is refused, and the opt-out does not lift
    # refuse_own_storage.
    with pytest.raises(ValueError, match="refused address"):
        storage.download_audio_from_url(own, max_retries=1)
    with pytest.raises(ValueError, match="refused address"):
        storage.download_audio_from_url(
            ON_STORAGE,
            max_retries=1,
            refuse_own_storage=True,
            allow_storage_address=True,
        )
    network.open_pool.assert_not_called()


CALL = "6a6a6a6a-6a6a-4a6a-8a6a-6a6a6a6a6a6a"
OTHER_CALL = "6b6b6b6b-6b6b-4b6b-8b6b-6b6b6b6b6b6b"
HOSTED = f"https://{BUCKET}.s3.us-east-1.amazonaws.com"


def _calls_and_no_projects():
    """Owner lookups for CALL (ORG's) and OTHER_CALL (OTHER_ORG's)."""
    calls: dict[str, str] = {CALL: ORG, OTHER_CALL: OTHER_ORG}
    return (
        patch("tfc.utils.storage._organization_of_project", return_value=None),
        patch("tfc.utils.storage._organization_of_call", side_effect=calls.get),
    )


@pytest.mark.parametrize(
    "key",
    [
        # Generated speech, which names no organization.
        f"tempcust/{UPLOAD}.mp3",
        # A simulated call's recording in each form its writers give it.
        f"call-recordings/{ORG}/{CALL}/20261224T080000_recording.mp3",
        f"call-recordings/unknown-project/vapi/{CALL}/v1-recording.wav",
        f"call-recordings/{CALL}/1700000000_recording.mp3",
    ],
)
def test_our_own_audio_link_put_into_a_dataset_is_kept(network, key):
    own: str = f"https://files.example.test/{BUCKET}/{key}"
    network.client.get_object.return_value.read.side_effect = [AUDIO, b""]
    projects, calls = _calls_and_no_projects()
    with (
        projects,
        calls,
        patch("tfc.utils.storage.get_audio_duration", return_value=2.5) as measure,
    ):
        assert storage.upload_audio_to_s3_duration(own, org_id=ORG) == (own, 2.5)
    measure.assert_called_once_with(AUDIO)
    network.client.get_object.assert_called_once_with(BUCKET, key)
    network.open_pool.assert_not_called()
    network.client.put_object.assert_not_called()


@pytest.mark.parametrize(
    "key",
    [
        f"call-recordings/{OTHER_ORG}/{CALL}/20261224T080000_recording.mp3",
        f"call-recordings/unknown-project/vapi/{OTHER_CALL}/v1-recording.wav",
        f"call-recordings/{OTHER_CALL}/1700000000_recording.mp3",
        # Not the ownerless upload form: a name no writer gives, a folder with
        # another organization's id, audio cut for an evaluation.
        "tempcust/notes.mp3",
        f"tempcust/{UPLOAD}/{UPLOAD}.mp3",
        f"tempaudio/{UPLOAD}",
        f"harness-design-documents/{UPLOAD}.mp3",
        # Another organization's id where a provider's call id may stand: as
        # written, without dashes, percent-encoded. Not that form: a folder more.
        f"call-recordings/{OTHER_ORG}/1700000000_recording.mp3",
        f"call-recordings/{OTHER_ORG.replace('-', '')}/1700000000_recording.mp3",
        f"call-recordings/%34{OTHER_ORG[1:]}/1700000000_recording.mp3",
        f"call-recordings/{UPLOAD}/vapi/1700000000_recording.mp3",
    ],
)
@pytest.mark.parametrize("base", [f"https://files.example.test/{BUCKET}", HOSTED])
def test_an_audio_link_of_another_owner_is_not_measured(network, base, key):
    projects, calls = _calls_and_no_projects()
    with projects, calls, pytest.raises(OwnStorageAudioRefused):
        storage.upload_audio_to_s3_duration(f"{base}/{key}", org_id=ORG)
    network.client.get_object.assert_not_called()
    network.open_pool.assert_not_called()


# Older call recordings, filed under the voice provider's own call id (a UUID
# from Vapi, not one from Retell): nothing in the key says whose they are.
@pytest.mark.parametrize("call_id", [UPLOAD, "call_0f0f0f0f0f0f0f0f"])
@pytest.mark.parametrize(
    "arguments",
    [
        # A dataset's cell, with its organization and (a cell written through
        # dataset_cell_media) without one; audio attached to a prompt.
        {"object_key": f"audio/{UPLOAD}/{UPLOAD}", "org_id": ORG},
        {"object_key": f"audio/{UPLOAD}/{UPLOAD}"},
        {"key_prefix": f"tempcust/{ORG}", "org_id": ORG},
    ],
)
@pytest.mark.parametrize(
    # Hosted, and a self-hosted store that has a public address.
    "base",
    [HOSTED, f"https://files.example.test/{BUCKET}"],
)
def test_a_provider_recording_is_measured_by_its_link_only(
    network, base, call_id, arguments
):
    link: str = f"{base}/call-recordings/{call_id}/{UPLOAD}.mp3"
    projects, calls = _calls_and_no_projects()
    with (
        projects,
        calls,
        patch("tfc.utils.storage.get_audio_duration", return_value=2.5) as measure,
    ):
        assert storage.upload_audio_to_s3_duration(link, **arguments) == (link, 2.5)
        measure.assert_called_once_with(AUDIO)
        network.open_pool.assert_called_once()
        # Neither a bucket that refuses the link nor a store on a private
        # address is read around with our own credentials.
        network.open_pool.return_value.request.side_effect = lambda *a, **k: _upstream(
            403
        )
        with pytest.raises(ValueError, match="403"):
            storage.upload_audio_to_s3_duration(link, **arguments)
        assert network.open_pool.call_count == 2
        private = dict.fromkeys(ADDRESSES, "10.0.0.9")
        with patch.dict(ADDRESSES, private), pytest.raises(ValueError):
            storage.upload_audio_to_s3_duration(link, **arguments)
        assert network.open_pool.call_count == 2
    network.client.get_object.assert_not_called()
    network.client.put_object.assert_not_called()


def test_the_duration_probe_downloads_other_urls_without_the_opt_out(network):
    # Our bucket on our host, but no key parses: a query string, on the port
    # the endpoint listens on (refused), and another port (downloaded).
    queried: str = f"https://files.example.test/{BUCKET}/tempcust/{ORG}/a.wav?v=1"
    other_port: str = f"https://files.example.test:8443/{BUCKET}/tempcust/{ORG}/a.wav"
    real = storage.download_audio_from_url
    with (
        patch.object(storage, "download_audio_from_url", wraps=real) as download,
        patch("tfc.utils.storage.get_audio_duration", return_value=2.5),
    ):
        with pytest.raises(ValueError, match="refused address"):
            storage.upload_audio_to_s3_duration(queried, org_id=ORG)
        network.open_pool.assert_not_called()
        result = storage.upload_audio_to_s3_duration(other_port, org_id=ORG)
        assert result == (other_port, 2.5)
    assert download.call_args_list == [call(queried), call(other_port)]
    network.open_pool.assert_called_once()
    network.client.get_object.assert_not_called()
    network.client.put_object.assert_not_called()


def test_the_upload_helper_still_fetches_an_external_url(network):
    # Not our bucket: downloaded as an external file, without the opt-out,
    # as before. The synthetic bytes do not decode, so it fails after that.
    real = storage.download_audio_from_url
    with patch.object(storage, "download_audio_from_url", wraps=real) as download:
        with pytest.raises(ValueError):
            storage.upload_audio_to_s3_duration(ELSEWHERE)
    download.assert_called_once_with(ELSEWHERE)
    network.open_pool.assert_called_once()
    network.client.get_object.assert_not_called()
    network.client.put_object.assert_not_called()


def test_restricted_read_refuses_public_address_when_endpoint_lookup_times_out(
    network,
):
    gate = threading.Event()

    def slow_storage_lookup(host: str, *args, **kwargs) -> list[tuple]:
        if host == "files.example.test":
            gate.wait(timeout=5.0)
            return []
        return _answer(host, *args, **kwargs)

    try:
        with (
            patch.object(storage_client, "_ENDPOINT_LOOKUP_TIMEOUT_SECONDS", 0.05),
            patch.object(storage_client.socket, "getaddrinfo", slow_storage_lookup),
        ):
            with pytest.raises(ValueError, match="refused address") as exc:
                _read(f"https://{STORAGE_ADDRESS}/{BUCKET}/{OTHER_KEY}")
            assert isinstance(exc.value.__cause__, SsrfBlocked)
            network.open_pool.assert_not_called()
            network.client.get_object.assert_not_called()

            # A different port than the timed-out storage listener is still allowed.
            assert (
                _read(f"https://cdn.example.test:8443/recordings/{UPLOAD}.wav") == AUDIO
            )
            network.open_pool.assert_called_once()
    finally:
        gate.set()


def test_unresolvable_storage_endpoint_still_allows_external_read(network, monkeypatch):
    monkeypatch.setenv("MINIO_URL", "https://missing.example.test")
    monkeypatch.setattr(
        "tfc.settings.settings.MINIO_URL", "https://missing.example.test"
    )
    assert _read(f"https://elsewhere.example.test/recordings/{UPLOAD}.wav") == AUDIO
    network.open_pool.assert_called_once()
