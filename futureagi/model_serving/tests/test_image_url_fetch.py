"""Image URLs for the embedding models are fetched over the IP-pinned fetcher."""

from __future__ import annotations

import io
from unittest.mock import patch

import pytest
import urllib3
from app.utils import utils
from app.utils.utils import (
    MAX_SERVING_IMAGE_BYTES,
    AudioFetchBlockedError,
    safe_download_media_bytes,
)
from PIL import Image

_URL = "https://images.example.test/cat.png"


def _png_bytes() -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (2, 3), "red").save(buffer, format="PNG")
    return buffer.getvalue()


def _answer(status: int, body: bytes = b"") -> tuple:
    return status, urllib3.HTTPHeaderDict({"Content-Type": "image/png"}), body


def test_image_cap_is_twenty_mebibytes():
    assert MAX_SERVING_IMAGE_BYTES == 20 * 1024 * 1024


def test_image_bytes_come_from_the_pinned_fetcher_with_the_given_cap():
    body = _png_bytes()
    with patch.object(
        utils, "_fetch_pinned_once", return_value=_answer(200, body)
    ) as fetch:
        data, headers = safe_download_media_bytes(
            _URL,
            max_bytes=MAX_SERVING_IMAGE_BYTES,
            timeout=10,
            headers={"User-Agent": "embedding-test"},
        )

    assert data == body
    assert headers["Content-Type"] == "image/png"
    fetch.assert_called_once_with(
        _URL,
        headers={"User-Agent": "embedding-test"},
        timeout=10,
        max_bytes=MAX_SERVING_IMAGE_BYTES,
    )


@pytest.mark.parametrize("status", [204, 302, 403, 404, 500])
def test_image_fetch_refuses_any_answer_but_200(status: int):
    with patch.object(utils, "_fetch_pinned_once", return_value=_answer(status)):
        with pytest.raises(ValueError, match=str(status)):
            safe_download_media_bytes(_URL, max_bytes=MAX_SERVING_IMAGE_BYTES)


@pytest.mark.parametrize(
    "url",
    [
        "file:///etc/passwd",
        "http://127.0.0.1/cat.png",
        "http://169.254.169.254/latest/meta-data/",
        "http://metadata.google.internal/computeMetadata/v1/",
        "http://user:pass@93.184.216.34/cat.png",
    ],
)
def test_image_fetch_refuses_non_public_or_credentialed_targets(url: str):
    with pytest.raises(AudioFetchBlockedError):
        safe_download_media_bytes(url, max_bytes=MAX_SERVING_IMAGE_BYTES)


def test_image_embedding_preprocess_opens_a_fetched_url_image():
    from app.servable_models.embedding_models import ImageEmbeddingModel

    with patch.object(
        utils, "_fetch_pinned_once", return_value=_answer(200, _png_bytes())
    ) as fetch:
        image = ImageEmbeddingModel.preprocess(None, _URL)

    assert image.size == (2, 3)
    assert fetch.call_args.kwargs["max_bytes"] == MAX_SERVING_IMAGE_BYTES


def test_image_text_embedding_preprocess_opens_a_fetched_url_image():
    from app.servable_models.embedding_models import ImageTextEmbeddingModel

    with patch.object(
        utils, "_fetch_pinned_once", return_value=_answer(200, _png_bytes())
    ) as fetch:
        result = ImageTextEmbeddingModel.preprocess(None, _URL)

    assert result["type"] == "image"
    assert result["data"].size == (2, 3)
    assert fetch.call_args.kwargs["max_bytes"] == MAX_SERVING_IMAGE_BYTES


def test_a_refused_image_url_reaches_the_caller_as_a_fetch_failure():
    from app.servable_models.embedding_models import ImageEmbeddingModel

    with pytest.raises(ValueError, match="Failed to fetch image from URL"):
        ImageEmbeddingModel.preprocess(None, "http://127.0.0.1/cat.png")
