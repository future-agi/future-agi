"""Script scenario URLs: the create-time check and the guarded script fetch.

The real ``safe_fetch`` guard runs; only DNS and the HTTP pool's request are
stubbed, as in ``ee/falcon_ai/tests/test_url_fetcher.py``. All hosts and
addresses are synthetic.
"""

import io
import ipaddress
import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import urllib3
from rest_framework import serializers
from structlog.testing import capture_logs

from simulate.utils import script_url as script_url_module
from simulate.utils.script_url import (
    SCRIPT_MAX_BYTES,
    SCRIPT_UNAVAILABLE,
    SCRIPT_URL_NOT_ALLOWED,
    fetch_script,
    script_info,
    script_url_error,
)
from tfc.utils.storage import upload_key_prefix

PUBLIC_IP = "93.184.216.34"
SCRIPT_TEXT = "Agent: Hello, how can I help?\nUser: I want to book a visit."

# Synthetic upload bucket, organizations and object name.
BUCKET = "synthetic-uploads"
ORG_A = "00000000-0000-4000-8000-00000000000a"
ORG_B = "00000000-0000-4000-8000-00000000000b"
OBJECT = "0b6f6a4e-1d2c-4f3a-9b8c-7d6e5f4a3b2c.txt"
KEY_A = f"{upload_key_prefix(ORG_A)}/{OBJECT}"
MINIO_DEFAULT = "http://localhost:9005"


@pytest.fixture
def script_network(monkeypatch):
    network = SimpleNamespace(
        requests=[],
        lookups=[],
        addresses={},
        error=None,
        routes={
            "/script.txt": (
                200,
                {"Content-Type": "text/plain; charset=utf-8"},
                SCRIPT_TEXT.encode(),
            ),
            "/missing.txt": (404, {"Content-Type": "text/plain"}, b"Not found"),
            "/empty.txt": (200, {"Content-Type": "text/plain"}, b""),
        },
    )

    def resolve(host, port, *args, **kwargs):
        network.lookups.append(host)
        try:
            default_ip = str(ipaddress.ip_address(host))
        except ValueError:
            default_ip = PUBLIC_IP
        return [
            (None, None, None, None, (ip, 0))
            for ip in network.addresses.get(host, [default_ip])
        ]

    def pool_request(pool, method, path, *, headers, redirect, preload_content):
        assert method == "GET"
        assert redirect is False
        assert preload_content is False
        network.requests.append(path)
        if network.error is not None:
            raise network.error
        status, response_headers, body = network.routes[path.split("?")[0]]
        return urllib3.HTTPResponse(
            status=status,
            headers=response_headers,
            body=io.BytesIO(body),
            preload_content=False,
        )

    monkeypatch.setattr("tfc.utils.ssrf_guard.socket.getaddrinfo", resolve)
    monkeypatch.setattr(urllib3.HTTPConnectionPool, "request", pool_request)
    return network


def _failure_events(events):
    return [e for e in events if e["event"] == "scenario_script_not_loaded"]


def test_size_cap_is_one_mebibyte():
    assert SCRIPT_MAX_BYTES == 1024 * 1024


def test_public_https_url_loads_the_script(script_network):
    url = "https://scripts.example.com/script.txt"

    assert fetch_script(url) == SCRIPT_TEXT
    assert script_network.requests == ["/script.txt"]
    assert script_info(url, SCRIPT_TEXT) == {"has_script": True, "status": "loaded"}


@pytest.mark.parametrize(
    "url",
    [
        "http://10.0.0.5/script.txt",
        "http://127.0.0.1/script.txt",
        "http://169.254.169.254/latest/meta-data/",
        "http://[::1]/script.txt",
        "http://[::ffff:10.0.0.5]/script.txt",
        "http://localhost/script.txt",
        "http://metadata.google.internal/script.txt",
        "http://redis/script.txt",
    ],
)
def test_private_literal_or_internal_name_is_refused_without_a_request(
    script_network, url
):
    assert fetch_script(url) is None
    assert script_network.requests == []


@pytest.mark.parametrize("addresses", [["10.0.0.5"], [PUBLIC_IP, "169.254.169.254"]])
def test_public_name_resolving_to_private_address_is_refused(script_network, addresses):
    script_network.addresses["scripts.example.com"] = addresses

    assert fetch_script("https://scripts.example.com/script.txt") is None
    assert script_network.requests == []


@pytest.mark.parametrize(
    "target",
    [
        "http://169.254.169.254/latest/meta-data/",
        "http://10.0.0.5/script.txt",
        "https://inner.example.com/script.txt",
        "file:///etc/passwd",
    ],
)
@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
def test_redirect_to_private_address_is_refused(script_network, target, status):
    script_network.addresses["inner.example.com"] = ["10.0.0.5"]
    script_network.routes["/start"] = (status, {"Location": target}, b"")

    assert fetch_script("https://scripts.example.com/start") is None
    assert script_network.requests == ["/start"]


def test_oversize_body_is_refused(script_network):
    script_network.routes["/big.txt"] = (
        200,
        {"Content-Type": "text/plain"},
        b"a" * (SCRIPT_MAX_BYTES + 1),
    )

    assert fetch_script("https://scripts.example.com/big.txt") is None
    assert script_network.requests == ["/big.txt"]


def test_body_at_the_cap_still_loads(script_network):
    script_network.routes["/full.txt"] = (
        200,
        {"Content-Type": "text/plain"},
        b"a" * SCRIPT_MAX_BYTES,
    )

    assert fetch_script("https://scripts.example.com/full.txt") == (
        "a" * SCRIPT_MAX_BYTES
    )


@pytest.mark.parametrize(
    "error",
    [
        TimeoutError("URL fetch deadline exceeded."),
        urllib3.exceptions.ReadTimeoutError(None, "/script.txt", "Read timed out."),
    ],
)
def test_timeout_gives_no_script(script_network, error):
    script_network.error = error

    assert fetch_script("https://scripts.example.com/script.txt") is None


@pytest.mark.parametrize("path", ["/missing.txt", "/empty.txt"])
def test_non_2xx_or_empty_body_gives_no_script(script_network, path):
    assert fetch_script(f"https://scripts.example.com{path}") is None


def test_unresolvable_name_gives_no_script(script_network, monkeypatch):
    import socket

    def fail(host, port, *args, **kwargs):
        raise socket.gaierror("synthetic lookup failure")

    monkeypatch.setattr("tfc.utils.ssrf_guard.socket.getaddrinfo", fail)

    assert fetch_script("https://scripts.example.com/script.txt") is None
    assert script_network.requests == []


def test_every_failure_records_the_same_generic_state():
    url = "https://scripts.example.com/script.txt"

    assert script_info(url, None) == {
        "has_script": False,
        "status": SCRIPT_UNAVAILABLE,
    }
    assert script_info(url, "") == script_info(url, None)
    assert script_info(None, None) == {"has_script": False}


def test_failure_is_logged_without_query_string(script_network):
    url = "https://scripts.example.com/missing.txt?token=synthetic-secret"

    with capture_logs() as events:
        assert fetch_script(url) is None

    [event] = _failure_events(events)
    assert event["url"] == "https://scripts.example.com/missing.txt"
    assert event["reason"] == "status"
    assert event["status_code"] == 404
    assert "synthetic-secret" not in str(events)


@pytest.mark.parametrize(
    ("setup", "url", "reason"),
    [
        (None, "http://10.0.0.5/script.txt", "refused"),
        ("private_dns", "https://scripts.example.com/script.txt", "refused"),
        ("timeout", "https://scripts.example.com/script.txt", "timeout"),
        ("big", "https://scripts.example.com/big.txt", "too_large"),
    ],
)
def test_reason_is_logged_server_side(script_network, setup, url, reason):
    if setup == "private_dns":
        script_network.addresses["scripts.example.com"] = ["10.0.0.5"]
    elif setup == "timeout":
        script_network.error = TimeoutError("URL fetch deadline exceeded.")
    elif setup == "big":
        script_network.routes["/big.txt"] = (
            200,
            {"Content-Type": "text/plain"},
            b"a" * (SCRIPT_MAX_BYTES + 1),
        )

    with capture_logs() as events:
        assert fetch_script(url) is None

    [event] = _failure_events(events)
    assert event["reason"] == reason


def test_fetch_uses_the_cap_and_a_total_timeout(monkeypatch):
    seen = {}

    def fake_safe_fetch(url, **kwargs):
        seen.update(kwargs)
        return SimpleNamespace(
            status_code=200,
            headers={"Content-Type": "text/plain"},
            content=SCRIPT_TEXT.encode(),
        )

    monkeypatch.setattr(script_url_module, "safe_fetch", fake_safe_fetch)

    assert fetch_script("https://scripts.example.com/script.txt") == SCRIPT_TEXT
    assert seen["method"] == "GET"
    assert seen["max_bytes"] == SCRIPT_MAX_BYTES
    assert seen["total_timeout"] == script_url_module.SCRIPT_FETCH_TIMEOUT_SECONDS
    assert set(seen["allowed_schemes"]) == {"http", "https"}


# ============================================================================
# Create-time check
# ============================================================================


@pytest.mark.parametrize(
    "url",
    [
        "https://scripts.example.com/script.txt",
        "http://scripts.example.com/script.txt",
        "https://93.184.216.34/script.txt",
        "https://scripts.example.com/download?id=42",
    ],
)
def test_create_time_check_accepts_public_http_urls(url):
    assert script_url_error(url) is None


@pytest.mark.parametrize(
    "url",
    [
        "javascript:alert(1)",
        "file:///etc/passwd",
        "ftp://scripts.example.com/script.txt",
        "data:text/plain,hello",
        "https://user:pass@scripts.example.com/script.txt",
        "https://user@scripts.example.com/script.txt",
        "http://127.0.0.1/script.txt",
        "http://10.0.0.5/script.txt",
        "http://192.168.1.10/script.txt",
        "http://169.254.169.254/latest/meta-data/",
        "http://[::1]/script.txt",
        "http://[fd00::1]/script.txt",
        "http://localhost/script.txt",
        "http://metadata.google.internal/script.txt",
        "http://backend.default.svc.cluster.local/script.txt",
        "http://redis/script.txt",
        "https:///script.txt",
        "https://scripts.example.com:99999/script.txt",
        "",
        None,
    ],
)
def test_create_time_check_refuses(url):
    assert script_url_error(url) == SCRIPT_URL_NOT_ALLOWED


@pytest.mark.parametrize(
    "url",
    [
        "javascript:alert(1)",
        "file:///etc/passwd",
        "https://user:pass@scripts.example.com/script.txt",
        "http://169.254.169.254/latest/meta-data/",
    ],
)
def test_service_refuses_bad_script_url_before_writing(monkeypatch, url):
    from simulate.models import AgentDefinition, Scenarios, SimulatorAgent
    from simulate.services.scenario_service import ServiceError, create_scenario

    managers = {}
    for model in (AgentDefinition, Scenarios, SimulatorAgent):
        managers[model] = MagicMock()
        monkeypatch.setattr(model, "objects", managers[model])

    result = create_scenario(
        name="Script scenario",
        description="",
        scenario_type="script",
        source_type="agent_definition",
        agent_definition_id="00000000-0000-0000-0000-000000000001",
        organization=None,
        workspace=None,
        user=None,
        script_url=url,
    )

    assert isinstance(result, ServiceError)
    assert result.code == "VALIDATION_ERROR"
    assert result.message == SCRIPT_URL_NOT_ALLOWED
    for manager in managers.values():
        assert manager.mock_calls == []


# ============================================================================
# Scripts uploaded to our own storage
# ============================================================================


class _StoredObject:
    """What the storage client's get_object returns, over synthetic bytes."""

    def __init__(self, body: bytes):
        self._body = io.BytesIO(body)
        self.headers = {"Content-Type": "text/plain"}
        self.served = 0
        self.closed = False
        self.released = False

    def read(self, amt=None):
        chunk = self._body.read(amt)
        self.served += len(chunk)
        return chunk

    def close(self):
        self.closed = True

    def release_conn(self):
        self.released = True


@pytest.fixture
def own_storage(monkeypatch, settings):
    """The self-hosted defaults (STORAGE_BACKEND=minio, MinIO behind
    MINIO_URL=http://localhost:9005, reached internally at minio:9000) with a
    stand-in storage client holding synthetic objects."""
    storage_client = script_url_module.storage_client
    settings.UPLOAD_BUCKET_NAME = BUCKET
    monkeypatch.setattr(storage_client, "STORAGE_BACKEND", "minio")
    monkeypatch.setenv("S3_ENDPOINT_URL", "http://minio:9000")
    store = SimpleNamespace(objects={}, reads=[], responses=[])

    def use_backend(backend, minio_url=MINIO_DEFAULT):
        monkeypatch.setattr(storage_client, "STORAGE_BACKEND", backend)
        monkeypatch.setenv("MINIO_URL", minio_url)
        monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
        # Own-storage URLs are read on MINIO_URL as the environment and the
        # settings give it.
        monkeypatch.setattr("tfc.settings.settings.MINIO_URL", minio_url)

    def get_object(bucket, key):
        store.reads.append((bucket, key))
        response = _StoredObject(store.objects[(bucket, key)])
        store.responses.append(response)
        return response

    client = MagicMock()
    client.get_object.side_effect = get_object
    monkeypatch.setattr(storage_client, "get_storage_client", lambda: client)
    store.use_backend = use_backend
    store.url = lambda key=KEY_A: storage_client.get_object_url(BUCKET, key)
    use_backend("minio")
    return store


@pytest.mark.parametrize("minio_url", [MINIO_DEFAULT, "http://minio:9000"])
def test_own_upload_is_accepted_and_read_with_the_storage_client(
    script_network, own_storage, minio_url
):
    own_storage.use_backend("minio", minio_url)
    url = own_storage.url()
    assert url == f"{minio_url}/{BUCKET}/tempcust/{ORG_A}/{OBJECT}"
    own_storage.objects[(BUCKET, KEY_A)] = SCRIPT_TEXT.encode()

    assert script_url_error(url, ORG_A) is None
    assert script_url_error(url, uuid.UUID(ORG_A)) is None
    assert fetch_script(url, ORG_A) == SCRIPT_TEXT
    assert own_storage.reads == [(BUCKET, KEY_A)]
    [response] = own_storage.responses
    assert response.closed and response.released
    # Never over HTTP, and the browser-facing host is never resolved.
    assert script_network.requests == []
    assert script_network.lookups == []


def test_own_upload_on_s3_is_read_with_the_storage_client(script_network, own_storage):
    own_storage.use_backend("s3")
    url = own_storage.url()
    assert url.startswith(f"https://{BUCKET}.s3.us-east-1.amazonaws.com/")
    own_storage.objects[(BUCKET, KEY_A)] = SCRIPT_TEXT.encode()

    assert fetch_script(url, ORG_A) == SCRIPT_TEXT
    assert own_storage.reads == [(BUCKET, KEY_A)]
    assert script_network.requests == []


@pytest.mark.parametrize(("saved_on", "now_on"), [("s3", "gcs"), ("gcs", "s3")])
def test_own_upload_saved_before_uploads_moved_still_loads(
    script_network, own_storage, saved_on, now_on
):
    own_storage.use_backend(saved_on)
    url = own_storage.url()
    own_storage.use_backend(now_on)
    assert url != own_storage.url()
    own_storage.objects[(BUCKET, KEY_A)] = SCRIPT_TEXT.encode()

    assert script_url_error(url, ORG_A) is None
    assert fetch_script(url, ORG_A) == SCRIPT_TEXT
    assert own_storage.reads == [(BUCKET, KEY_A)]
    # Another organization's stays refused under either form.
    assert script_url_error(url, ORG_B) == SCRIPT_URL_NOT_ALLOWED
    assert fetch_script(url, ORG_B) is None
    assert own_storage.reads == [(BUCKET, KEY_A)]
    assert script_network.requests == []


@pytest.mark.parametrize(
    "url",
    [
        f"http://{BUCKET}.s3.us-east-1.amazonaws.com/{KEY_A}",
        f"https://{BUCKET}.s3.us-east-1.amazonaws.com/{KEY_A}?x=1",
        f"https://{BUCKET}.s3.us-east-1.amazonaws.com/{KEY_A}#f",
        f"https://{BUCKET}.s3.us-east-1.amazonaws.com//{KEY_A}",
        f"https://{BUCKET}.s3.us-east-1.amazonaws.com/knowledge-base/{ORG_A}/{OBJECT}",
        f"https://{BUCKET}.s3.us-east-1.amazonaws.com/tempcust/{ORG_A}/%2e%2e/{OBJECT}",
        f"https://u:p@{BUCKET}.s3.us-east-1.amazonaws.com/{KEY_A}",
    ],
)
def test_a_moved_upload_is_accepted_only_as_the_app_wrote_it(
    script_network, own_storage, url
):
    own_storage.use_backend("gcs")
    own_storage.objects[(BUCKET, KEY_A)] = SCRIPT_TEXT.encode()

    assert script_url_error(url, ORG_A) == SCRIPT_URL_NOT_ALLOWED
    assert fetch_script(url, ORG_A) is None
    assert own_storage.reads == []
    assert script_network.requests == []


def test_own_upload_at_the_cap_still_loads(own_storage):
    own_storage.objects[(BUCKET, KEY_A)] = b"a" * SCRIPT_MAX_BYTES

    assert fetch_script(own_storage.url(), ORG_A) == "a" * SCRIPT_MAX_BYTES


@pytest.mark.parametrize("size", [SCRIPT_MAX_BYTES + 1, 4 * SCRIPT_MAX_BYTES])
def test_oversize_own_upload_gives_the_generic_state(own_storage, size):
    own_storage.objects[(BUCKET, KEY_A)] = b"a" * size
    url = own_storage.url()

    with capture_logs() as events:
        assert fetch_script(url, ORG_A) is None

    [event] = _failure_events(events)
    assert event["reason"] == "too_large"
    assert event["source"] == "storage"
    [response] = own_storage.responses
    assert response.served <= SCRIPT_MAX_BYTES + 1
    assert response.closed and response.released
    assert script_info(url, None) == {"has_script": False, "status": SCRIPT_UNAVAILABLE}


@pytest.mark.parametrize("body", [None, b"", b"  \n"])
def test_missing_or_empty_own_upload_gives_the_generic_state(own_storage, body):
    if body is not None:
        own_storage.objects[(BUCKET, KEY_A)] = body

    with capture_logs() as events:
        assert fetch_script(own_storage.url(), ORG_A) is None

    [event] = _failure_events(events)
    assert event["reason"] in {"error", "empty"}


@pytest.mark.parametrize("backend", ["minio", "s3", "gcs"])
@pytest.mark.parametrize("caller", [ORG_B, None, "", "../" + ORG_A])
def test_another_organizations_upload_is_refused(
    script_network, own_storage, backend, caller
):
    own_storage.use_backend(backend)
    url = own_storage.url()
    own_storage.objects[(BUCKET, KEY_A)] = SCRIPT_TEXT.encode()

    assert script_url_error(url, caller) == SCRIPT_URL_NOT_ALLOWED
    assert fetch_script(url, caller) is None
    # Refused outright: not read with the storage client, and not fetched over
    # HTTP either, though the S3 and GCS hosts are public.
    assert own_storage.reads == []
    assert script_network.requests == []
    assert script_network.lookups == []


@pytest.mark.parametrize(
    "url",
    [
        # Another bucket on our MinIO host.
        f"{MINIO_DEFAULT}/other-bucket/tempcust/{ORG_A}/{OBJECT}",
        # Our bucket, but not an upload of the caller's organization.
        f"{MINIO_DEFAULT}/{BUCKET}/tempcust/{OBJECT}",
        f"{MINIO_DEFAULT}/{BUCKET}/harness-sources/{ORG_A}/{OBJECT}",
        f"{MINIO_DEFAULT}/{BUCKET}/knowledge-base/{ORG_A}/{OBJECT}",
        f"{MINIO_DEFAULT}/{BUCKET}/tempcust/{ORG_A}/nested/{OBJECT}",
        f"{MINIO_DEFAULT}/{BUCKET}/tempcust/{ORG_A}/../../harness-sources/a.txt",
        f"{MINIO_DEFAULT}/{BUCKET}/tempcust/{ORG_A}/%2e%2e/{OBJECT}",
        f"{MINIO_DEFAULT}/{BUCKET}/tempcust/{ORG_A}/script.txt",
        f"{MINIO_DEFAULT}/{BUCKET}/tempcust/{ORG_A}/",
        f"{MINIO_DEFAULT}/{BUCKET}/",
        f"{MINIO_DEFAULT}/{BUCKET}/tempcust/{ORG_A}/{OBJECT}?x=1",
        f"{MINIO_DEFAULT}/{BUCKET}/tempcust/{ORG_A}/{OBJECT}#f",
        # Our host in another form than the configured origin.
        f"http://localhost:9006/{BUCKET}/tempcust/{ORG_A}/{OBJECT}",
        f"http://localhost/{BUCKET}/tempcust/{ORG_A}/{OBJECT}",
        f"https://localhost:9005/{BUCKET}/tempcust/{ORG_A}/{OBJECT}",
        f"http://LOCALHOST:9005/{BUCKET}/tempcust/{ORG_A}/{OBJECT}",
        f"http://minio:9000/{BUCKET}/tempcust/{ORG_A}/{OBJECT}",
        f"http://127.0.0.1:9005/{BUCKET}/tempcust/{ORG_A}/{OBJECT}",
        # Other private hosts.
        f"http://10.0.0.5:9005/{BUCKET}/tempcust/{ORG_A}/{OBJECT}",
        f"http://192.168.1.20:9000/{BUCKET}/tempcust/{ORG_A}/{OBJECT}",
        f"http://[::1]:9005/{BUCKET}/tempcust/{ORG_A}/{OBJECT}",
        f"http://storage.local/{BUCKET}/tempcust/{ORG_A}/{OBJECT}",
        f"http://minio/{BUCKET}/tempcust/{ORG_A}/{OBJECT}",
        # User information and port tricks around our host.
        f"http://evil.example@localhost:9005/{BUCKET}/tempcust/{ORG_A}/{OBJECT}",
        f"http://localhost:9005@evil.example/{BUCKET}/tempcust/{ORG_A}/{OBJECT}",
        f"http://u:p@localhost:9005/{BUCKET}/tempcust/{ORG_A}/{OBJECT}",
        f"http://localhost:9005.evil.example/{BUCKET}/tempcust/{ORG_A}/{OBJECT}",
    ],
)
def test_other_storage_and_private_urls_are_refused(script_network, own_storage, url):
    own_storage.objects[(BUCKET, KEY_A)] = SCRIPT_TEXT.encode()

    assert script_url_error(url, ORG_A) == SCRIPT_URL_NOT_ALLOWED
    assert fetch_script(url, ORG_A) is None
    assert own_storage.reads == []
    assert script_network.requests == []


@pytest.mark.parametrize(
    "host",
    [
        "localhost.9005.evil.example",
        f"{BUCKET}.s3.us-east-1.amazonaws.com.evil.example",
    ],
)
def test_look_alike_host_is_never_read_as_own_storage(
    script_network, own_storage, host
):
    """A public-looking name is not resolved at create time, so it is not
    refused there; it is never treated as our storage, and the fetch refuses it
    once it resolves to a private address."""
    url = f"http://{host}/{BUCKET}/tempcust/{ORG_A}/{OBJECT}"
    own_storage.objects[(BUCKET, KEY_A)] = SCRIPT_TEXT.encode()
    script_network.addresses[host] = ["127.0.0.1"]

    assert fetch_script(url, ORG_A) is None
    assert own_storage.reads == []
    assert script_network.requests == []


def test_service_refuses_another_organizations_upload(monkeypatch, own_storage):
    from simulate.models import AgentDefinition, Scenarios, SimulatorAgent
    from simulate.services.scenario_service import ServiceError, create_scenario

    managers = {}
    for model in (AgentDefinition, Scenarios, SimulatorAgent):
        managers[model] = MagicMock()
        monkeypatch.setattr(model, "objects", managers[model])

    result = create_scenario(
        name="Script scenario",
        description="",
        scenario_type="script",
        source_type="agent_definition",
        agent_definition_id="00000000-0000-0000-0000-000000000001",
        organization=SimpleNamespace(id=uuid.UUID(ORG_B)),
        workspace=None,
        user=None,
        script_url=own_storage.url(),
    )

    assert isinstance(result, ServiceError)
    assert result.message == SCRIPT_URL_NOT_ALLOWED
    for manager in managers.values():
        assert manager.mock_calls == []


@pytest.mark.parametrize(
    ("request_org", "accepted"),
    [(ORG_A, True), (ORG_B, False)],
)
def test_serializer_checks_the_upload_against_the_callers_organization(
    own_storage, request_org, accepted
):
    from simulate.serializers.requests.scenarios import ScenarioCreateRequestSerializer

    request = SimpleNamespace(
        organization=SimpleNamespace(id=uuid.UUID(request_org)), user=None
    )
    serializer = ScenarioCreateRequestSerializer(context={"request": request})
    url = own_storage.url()

    if accepted:
        assert serializer.validate_script_url(url) == url
    else:
        with pytest.raises(serializers.ValidationError):
            serializer.validate_script_url(url)
