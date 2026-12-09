"""A refused stored model endpoint in the run-prompt preview, end to end.

POST /model-hub/develops/preview_run_prompt_column/ on a stored Dataset with
stored Rows, for a stored CustomAIModel whose endpoint is the cloud metadata
address, a loopback address or a private-network address (as a literal, and
as a name that resolves to one). Both routes a stored model takes are run:

- ``custom``: CustomModelHandler POSTs to the endpoint through
  ``tfc.utils.ssrf_guard.guarded_post``;
- ``litellm``: an ``openai`` model with an ``api_base``, which litellm calls
  through the OpenAI SDK on the guarded httpx client.

The model rows are written with the ORM, as a row saved before the save-time
checks would be. The view, the credential lookup, RunPrompt, the handlers,
litellm and the OpenAI SDK are real. Only the network is faked:

- DNS (``FakeResolver``);
- the urllib3 pools ``guarded_post`` connects with (``FakeTransport``);
- httpcore's TCP connect, sync and async, where every httpx client (the
  guarded one included) opens its connection (``SdkConnections``);
- ``socket.connect`` toward every address under test, refused and recorded
  (``SocketTripwire``), so a connection opened by any other client is seen.

A refused endpoint gives 200 with one entry per row, as any per-row failure
of the preview does; each entry is the generic blocked text and no
connection is attempted. A public endpoint runs every row, one request each.
"""

import errno
import json
import socket
from urllib.parse import urlsplit

import httpcore
import pytest
from django.test import override_settings

from agentic_eval.core.llm import llm as llm_module
from model_hub.models.custom_models import CustomAIModel
from model_hub.models.develop_dataset import Dataset, Row
from tfc.utils import ssrf_guard
from tfc.utils.tests.guarded_post_fakes import (
    COMPLETION_BODY,
    FakeResolver,
    FakeTransport,
)
from tfc.utils.tests.loopback_endpoints import (
    MODEL_ANSWER,
    clear_proxy_env,
    completion_body,
)

pytestmark = pytest.mark.django_db

PREVIEW_URL = "/model-hub/develops/preview_run_prompt_column/"
DENY_ENV = "CUSTOM_MODEL_DENY_PRIVATE_ENDPOINTS"
ROWS = 3
BLOCKED = ssrf_guard.ENDPOINT_ERROR_MESSAGES["blocked"]

PUBLIC_NAME = "api.example.com"
PUBLIC_IP = "93.184.216.34"
METADATA_IP = "169.254.169.254"
PRIVATE_IP = "10.0.0.8"
PRIVATE_NAME = "lan-model.example"
LOOPBACK_IP = "127.0.0.1"
LOOPBACK_PORT = 18080

TENANT_KEY = "sk-tenant-preview"
PLATFORM_KEY = "sk-platform-preview"
CUSTOM_ANSWER = json.loads(COMPLETION_BODY)["choices"][0]["message"]["content"]

ROUTES = ["custom", "litellm"]
INTERNAL_BASES = {
    "metadata": f"http://{METADATA_IP}/v1",
    "loopback": f"http://{LOOPBACK_IP}:{LOOPBACK_PORT}/v1",
    "private_literal": f"http://{PRIVATE_IP}:8000/v1",
    "private_name": f"http://{PRIVATE_NAME}:8000/v1",
}
PUBLIC_BASES = {
    "custom": f"https://{PUBLIC_NAME}/v1",
    "litellm": f"http://{PUBLIC_NAME}/v1",
}


# ------------------------------------------------------------- the network ---


def _http_answer():
    body = completion_body()
    head = (
        b"HTTP/1.1 200 OK\r\n"
        b"Content-Type: application/json\r\n"
        b"Content-Length: %d\r\n\r\n" % len(body)
    )
    return [head, body]


class _RecordingStream(httpcore.MockStream):
    def __init__(self, buffer, sent):
        super().__init__(buffer)
        self._sent = sent

    def write(self, buffer, timeout=None):
        self._sent.append(bytes(buffer))


class _AsyncRecordingStream(httpcore.AsyncMockStream):
    def __init__(self, buffer, sent):
        super().__init__(buffer)
        self._sent = sent

    async def write(self, buffer, timeout=None):
        self._sent.append(bytes(buffer))


class SdkConnections:
    """httpcore's TCP connects: each one recorded by (address, port) and
    answered with a chat completion; nothing reaches a socket."""

    def __init__(self):
        self.connects = []
        self._sent = []

    def _open(self, host, port):
        self.connects.append((host, port))
        sent = []
        self._sent.append(sent)
        return sent

    def install(self, monkeypatch):
        connections = self

        def connect_tcp(backend, host, port, *args, **kwargs):
            return _RecordingStream(_http_answer(), connections._open(host, port))

        async def async_connect_tcp(backend, host, port, *args, **kwargs):
            return _AsyncRecordingStream(_http_answer(), connections._open(host, port))

        monkeypatch.setattr(httpcore.SyncBackend, "connect_tcp", connect_tcp)
        monkeypatch.setattr(httpcore.AnyIOBackend, "connect_tcp", async_connect_tcp)
        return self

    def requests(self):
        """The bytes written on each connection, in order."""
        return [b"".join(chunks) for chunks in self._sent]


def _watched(address):
    if not isinstance(address, tuple) or len(address) < 2:
        return False
    host, port = str(address[0]), address[1]
    if host in (METADATA_IP, PRIVATE_IP, PUBLIC_IP):
        return True
    return host == LOOPBACK_IP and port == LOOPBACK_PORT


class SocketTripwire:
    """Refuses and records every socket connect toward an address under test."""

    def __init__(self):
        self.attempts = []

    def install(self, monkeypatch):
        tripwire = self
        real_connect = socket.socket.connect
        real_connect_ex = socket.socket.connect_ex

        def connect(sock, address):
            if _watched(address):
                tripwire.attempts.append(address)
                raise ConnectionRefusedError(errno.ECONNREFUSED, "refused by test")
            return real_connect(sock, address)

        def connect_ex(sock, address):
            if _watched(address):
                tripwire.attempts.append(address)
                return errno.ECONNREFUSED
            return real_connect_ex(sock, address)

        monkeypatch.setattr(socket.socket, "connect", connect)
        monkeypatch.setattr(socket.socket, "connect_ex", connect_ex)
        return self


class Network:
    def __init__(self, monkeypatch):
        self.resolver = FakeResolver().install(monkeypatch)
        self.resolver.add(PUBLIC_NAME, PUBLIC_IP)
        self.resolver.add(PRIVATE_NAME, PRIVATE_IP)
        self.transport = FakeTransport().install(monkeypatch)
        self.sdk = SdkConnections().install(monkeypatch)
        self.tripwire = SocketTripwire().install(monkeypatch)

    def assert_no_connection(self):
        assert self.transport.pools == []
        assert self.transport.requests == []
        assert self.sdk.connects == []
        assert self.tripwire.attempts == []


# ---------------------------------------------------------------- fixtures ---


@pytest.fixture(autouse=True)
def _environment(monkeypatch):
    clear_proxy_env(monkeypatch)
    monkeypatch.delenv(DENY_ENV, raising=False)
    monkeypatch.setattr(llm_module, "LITELLM_NUM_RETRIES", 0)
    # A platform key in the environment must never reach a tenant endpoint.
    monkeypatch.setenv("OPENAI_API_KEY", PLATFORM_KEY)


@pytest.fixture
def hosted():
    with override_settings(CLOUD_DEPLOYMENT="US"):
        yield


@pytest.fixture
def self_hosted():
    with override_settings(CLOUD_DEPLOYMENT=""):
        yield


@pytest.fixture
def preview_dataset(organization, workspace):
    dataset = Dataset.objects.create(
        name="Endpoint preview fixture",
        organization=organization,
        workspace=workspace,
    )
    Row.objects.bulk_create([Row(dataset=dataset, order=i) for i in range(ROWS)])
    return dataset


@pytest.fixture
def network(monkeypatch, preview_dataset):
    # Installed once the dataset and its rows are stored.
    return Network(monkeypatch)


def _store_model(user, workspace, route, base):
    if route == "custom":
        provider = "custom"
        key_config = {
            "api_base": f"{base}/chat/completions",
            "headers": {"Authorization": f"Bearer {TENANT_KEY}"},
            "custom_provider": True,
        }
    else:
        provider = "openai"
        key_config = {
            "key": TENANT_KEY,
            "api_base": base,
            "extra_headers": {"Metadata-Flavor": "Google"},
        }
    return CustomAIModel.objects.create(
        user_model_id=f"{route}-preview-model",
        provider=provider,
        input_token_cost=0,
        output_token_cost=0,
        organization=user.organization,
        workspace=workspace,
        key_config=key_config,
        user=user,
        deleted=False,
    )


def _preview(client, dataset, model_name):
    return client.post(
        PREVIEW_URL,
        {
            "dataset_id": str(dataset.id),
            "name": "Endpoint preview",
            "first_n_rows": ROWS,
            "config": {
                "model": model_name,
                "messages": [
                    {"role": "user", "content": [{"type": "text", "text": "Say hello"}]}
                ],
                "output_format": "string",
            },
        },
        format="json",
    )


# ------------------------------------------------------------------- tests ---


@pytest.mark.parametrize("target", sorted(INTERNAL_BASES))
@pytest.mark.parametrize("route", ROUTES)
def test_hosted_preview_refuses_internal_endpoint_on_every_row(
    hosted, auth_client, user, workspace, preview_dataset, network, route, target
):
    base = INTERNAL_BASES[target]
    model = _store_model(user, workspace, route, base)

    response = _preview(auth_client, preview_dataset, model.user_model_id)

    assert response.status_code == 200, response.json()
    assert response.json()["result"]["responses"] == [BLOCKED] * ROWS
    network.assert_no_connection()
    assert urlsplit(base).hostname not in str(response.json())


@pytest.mark.parametrize("route", ROUTES)
def test_self_hosted_preview_refuses_metadata_endpoint_on_every_row(
    self_hosted, auth_client, user, workspace, preview_dataset, network, route
):
    model = _store_model(user, workspace, route, INTERNAL_BASES["metadata"])

    response = _preview(auth_client, preview_dataset, model.user_model_id)

    assert response.status_code == 200, response.json()
    assert response.json()["result"]["responses"] == [BLOCKED] * ROWS
    network.assert_no_connection()
    assert METADATA_IP not in str(response.json())


def test_hosted_preview_of_public_custom_endpoint_sends_one_request_per_row(
    hosted, auth_client, user, workspace, preview_dataset, network
):
    model = _store_model(user, workspace, "custom", PUBLIC_BASES["custom"])

    response = _preview(auth_client, preview_dataset, model.user_model_id)

    assert response.status_code == 200, response.json()
    assert response.json()["result"]["responses"] == [CUSTOM_ANSWER] * ROWS
    assert len(network.transport.requests) == ROWS
    assert {pool["host"] for pool in network.transport.pools} == {PUBLIC_IP}
    for request in network.transport.requests:
        assert json.loads(request["body"])["messages"][0]["role"] == "user"
        headers = {k.lower(): v for k, v in request["headers"].items()}
        assert headers["authorization"] == f"Bearer {TENANT_KEY}"
    assert network.sdk.connects == []
    assert network.tripwire.attempts == []


def test_hosted_preview_of_public_openai_endpoint_sends_one_request_per_row(
    hosted, auth_client, user, workspace, preview_dataset, network
):
    model = _store_model(user, workspace, "litellm", PUBLIC_BASES["litellm"])

    response = _preview(auth_client, preview_dataset, model.user_model_id)

    assert response.status_code == 200, response.json()
    assert response.json()["result"]["responses"] == [MODEL_ANSWER] * ROWS
    assert network.sdk.connects == [(PUBLIC_IP, 80)] * ROWS
    for sent in network.sdk.requests():
        lowered = sent.lower()
        assert sent.startswith(b"POST /v1/chat/completions HTTP/1.1\r\n")
        assert f"\r\nhost: {PUBLIC_NAME}\r\n".encode() in lowered
        assert f"\r\nauthorization: bearer {TENANT_KEY}\r\n".encode() in lowered
        assert b"metadata-flavor" not in lowered
        assert PLATFORM_KEY.encode() not in sent
    assert network.transport.requests == []
    assert network.tripwire.attempts == []
