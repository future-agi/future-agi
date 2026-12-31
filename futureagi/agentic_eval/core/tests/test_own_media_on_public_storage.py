"""Evaluations read our own media by its link when the store has a public address.

A self-hosted operator who opens the UI to other machines gives the file store a
public address (``MINIO_URL=https://files.example.com``). Dataset images and
audio are stored without a file extension, so evaluators look at the first bytes
behind the link. A media link in our own bucket is fetched there; a private
folder, another name for the same address and a private address stay refused.
Hosts, addresses and bytes are synthetic; nothing leaves the process.
"""

import socket
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
import urllib3

from agentic_eval.core.embeddings.serving_client import ModelServingClient
from agentic_eval.core.utils.functions import detect_input_type, fetch_media_url
from agentic_eval.core_evals.fi_evals.function.embedding_evals import _as_data_uri
from agentic_eval.core_evals.fi_utils.exceptions import MediaNotAccessibleError
from evaluations.engine.preprocessing import _fetch_url_bytes
from tfc.utils.ssrf_guard import SsrfBlocked
from tfc.utils.storage_client import storage_endpoint_address

BUCKET = "fi-content-dev"
FILES = f"https://files.example.test/{BUCKET}"
STORAGE_ADDRESS = "93.184.216.34"
DATASET = "a1a1a1a1-a1a1-4a1a-8a1a-a1a1a1a1a1a1"
OBJECT = "9e9e9e9e-9e9e-4e9e-8e9e-9e9e9e9e9e9e"
IMAGE = f"{FILES}/images/{DATASET}/{OBJECT}"
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR" + b"\x00" * 64
WAV = b"RIFF\x24\x00\x00\x00WAVEfmt " + b"\x00" * 24
PDF = b"%PDF-1.7\n"


@pytest.fixture
def store(monkeypatch):
    """MINIO_URL is https://files.example.test. Every name resolves to
    ``address``; every connection answers with ``body``."""
    for name in ("S3_ENDPOINT", "S3_ENDPOINT_URL", "S3_SECURE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("MINIO_URL", "https://files.example.test")
    monkeypatch.setattr("tfc.settings.settings.MINIO_URL", "https://files.example.test")
    state = SimpleNamespace(address=STORAGE_ADDRESS, body=PNG)

    def answer(host, *args, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (state.address, 0))]

    def respond(*args, **kwargs):
        response = Mock(status=200, headers=urllib3.HTTPHeaderDict())
        response.stream.return_value = iter([state.body])
        return response

    with (
        patch("tfc.utils.ssrf_guard.socket.getaddrinfo", side_effect=answer),
        patch("tfc.utils.ssrf_guard._open_pinned_pool") as open_pool,
        patch("tfc.utils.storage.UPLOAD_BUCKET_NAME", BUCKET),
    ):
        open_pool.return_value.request.side_effect = respond
        state.open_pool = open_pool
        yield state


@pytest.mark.parametrize(
    ("key", "body", "media_type"),
    [
        (f"images/{DATASET}/{OBJECT}", PNG, "image"),
        (f"audio/{DATASET}/{OBJECT}", WAV, "audio"),
        (f"documents/{DATASET}/{OBJECT}", PDF, "pdf"),
    ],
)
def test_the_type_of_a_dataset_file_is_read_from_its_link(store, key, body, media_type):
    store.body = body

    assert detect_input_type(f"{FILES}/{key}") == {"type": media_type}
    assert fetch_media_url(f"{FILES}/{key}").content == body


def test_an_agent_evaluator_gets_the_image_not_the_text_of_its_link(store):
    evaluator = pytest.importorskip("ee.evals.llm.agent_evaluator.evaluator")
    kept: dict = {}

    urls, types, keys = evaluator.AgentEvaluator.detect_eval_media(
        {"picture": IMAGE}, raise_on_unfetchable=True, kept_media=kept
    )

    assert (urls, types, keys) == ([IMAGE], {IMAGE: "image"}, {IMAGE: "picture"})
    assert kept[IMAGE][0] == PNG


def test_image_metrics_and_embeddings_read_the_image(store):
    assert _fetch_url_bytes(IMAGE)[0] == PNG
    assert _as_data_uri(IMAGE, "image/png", 1024).startswith("data:image/png;base64,")
    data_uri = ModelServingClient._process_image_input(Mock(), IMAGE)
    assert data_uri.startswith("data:image/jpeg;base64,")


@pytest.mark.parametrize(
    "url",
    [
        # A private folder, a folder no evaluator reads, and a folder spelled
        # another way.
        f"{FILES}/knowledge-base/{DATASET}/handbook.pdf",
        f"{FILES}/compare/{DATASET}/{OBJECT}",
        f"{FILES}/%69mages/{DATASET}/{OBJECT}",
        # Another bucket, another name for the address, and the address itself.
        f"https://files.example.test/other-bucket/images/{DATASET}/{OBJECT}",
        f"https://cdn.example.test/{BUCKET}/images/{DATASET}/{OBJECT}",
        f"https://{STORAGE_ADDRESS}/{BUCKET}/images/{DATASET}/{OBJECT}",
    ],
)
def test_any_other_link_to_the_storage_address_stays_refused(store, url):
    with pytest.raises(MediaNotAccessibleError):
        detect_input_type(url)
    with pytest.raises(SsrfBlocked, match="refused address"):
        fetch_media_url(url)
    assert _fetch_url_bytes(url) is None
    store.open_pool.assert_not_called()


@pytest.mark.parametrize("address", ["10.0.0.9", "127.0.0.1", "169.254.169.254"])
def test_our_own_link_on_a_private_address_stays_refused(store, address):
    store.address = address

    with pytest.raises(MediaNotAccessibleError):
        detect_input_type(IMAGE)
    with pytest.raises(SsrfBlocked):
        fetch_media_url(IMAGE)
    store.open_pool.assert_not_called()


@pytest.mark.parametrize(
    ("endpoint", "recording"),
    [
        (
            "https://nyc3.digitaloceanspaces.com",
            "https://recordings.nyc3.digitaloceanspaces.com/call",
        ),
        (
            "https://s3.eu-central-1.wasabisys.com",
            "https://s3.eu-central-1.wasabisys.com/recordings/call",
        ),
    ],
)
def test_a_customers_own_bucket_at_the_same_provider_is_read(
    store, monkeypatch, endpoint, recording
):
    """The provider serves every customer from the endpoint's addresses."""
    monkeypatch.setenv("MINIO_URL", endpoint)
    monkeypatch.setattr("tfc.settings.settings.MINIO_URL", endpoint)
    store.body = WAV

    assert detect_input_type(recording) == {"type": "audio"}
    assert not storage_endpoint_address(STORAGE_ADDRESS, 443)

    monkeypatch.setenv("MINIO_URL", "https://files.example.test")
    monkeypatch.setattr("tfc.settings.settings.MINIO_URL", "https://files.example.test")
    assert storage_endpoint_address(STORAGE_ADDRESS, 443)
