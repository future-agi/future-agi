"""Tests for ownership and real-image verification on feedback example images."""

from __future__ import annotations

import base64
import io
import uuid
from unittest.mock import patch

import pytest
from PIL import Image

from agentic_eval.core.embeddings.embedding_manager import EmbeddingManager
from agentic_eval.core.embeddings.feedback_image_guard import (
    process_feedback_examples_safely,
)

BUCKET = "fi-customer-data-dev"
S3_HOST = f"https://{BUCKET}.s3.us-east-1.amazonaws.com"


def _png_bytes() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (4, 4), color=(12, 34, 56)).save(buf, format="PNG")
    return buf.getvalue()


def _wav_bytes() -> bytes:
    return b"RIFF\x24\x00\x00\x00WAVEfmt \x10\x00\x00\x00\x01\x00\x01\x00\x40\x1f\x00\x00\x80\x3e\x00\x00\x02\x00\x10\x00data\x00\x00\x00\x00"


def _mp3_bytes() -> bytes:
    return b"ID3\x03\x00\x00\x00\x00\x00\x0fTIT2\x00\x00\x00\x05\x00\x00\x00test"


def _make_manager() -> EmbeddingManager:
    mgr = EmbeddingManager.__new__(EmbeddingManager)
    mgr.input_types = ["image"]
    return mgr


def _encode(value: str) -> str:
    return base64.urlsafe_b64encode(value.encode()).decode()


def _example(url: str, *, dataset_id: str) -> list[dict]:
    return [
        {
            "image_col": _encode(url),
            "dataset_id": dataset_id,
            "feedback_comment": "looks good",
            "feedback_value": "pass",
        }
    ]


@pytest.mark.unit
def test_verified_own_storage_image_reaches_judge():
    mgr = _make_manager()
    org_id = str(uuid.uuid4())
    dataset_id = str(uuid.uuid4())
    image_uuid = str(uuid.uuid4())
    url = f"{S3_HOST}/images/{dataset_id}/{image_uuid}"

    with (
        patch(
            "agentic_eval.core.embeddings.feedback_image_guard._dataset_belongs_to_org",
            return_value=True,
        ),
        patch(
            "agentic_eval.core.embeddings.feedback_image_guard._read_own_storage_object_with_content_type",
            return_value=("image/png", _png_bytes()),
        ),
        patch(
            "tfc.utils.storage.upload_image_to_s3",
            return_value=url,
        ) as mock_upload,
    ):
        content = process_feedback_examples_safely(
            mgr,
            [_example(url, dataset_id=dataset_id)],
            inputs=["image_col"],
            feedback_col_name="feedback_comment",
            corrected_label_col_name="feedback_value",
            organization_id=org_id,
        )

    mock_upload.assert_called_once()
    image_blocks = [b for b in content if b.get("type") == "image_url"]
    assert len(image_blocks) == 1
    assert image_blocks[0]["image_url"]["url"] == url


@pytest.mark.unit
def test_foreign_dataset_key_is_withheld():
    mgr = _make_manager()
    org_id = str(uuid.uuid4())
    row_dataset_id = str(uuid.uuid4())
    other_dataset_id = str(uuid.uuid4())
    url = f"{S3_HOST}/images/{other_dataset_id}/{uuid.uuid4()}"

    with (
        patch(
            "agentic_eval.core.embeddings.feedback_image_guard._dataset_belongs_to_org",
            return_value=True,
        ),
        patch(
            "agentic_eval.core.embeddings.feedback_image_guard._read_own_storage_object_with_content_type",
            return_value=("image/png", _png_bytes()),
        ) as mock_read,
        patch("tfc.utils.storage.upload_image_to_s3") as mock_upload,
    ):
        content = process_feedback_examples_safely(
            mgr,
            [_example(url, dataset_id=row_dataset_id)],
            inputs=["image_col"],
            feedback_col_name="feedback_comment",
            corrected_label_col_name="feedback_value",
            organization_id=org_id,
        )

    mock_read.assert_not_called()
    mock_upload.assert_not_called()
    assert not any(b.get("type") == "image_url" for b in content)
    assert any(b.get("text") == "[withheld-reference]" for b in content)


@pytest.mark.unit
def test_foreign_organization_key_is_withheld():
    mgr = _make_manager()
    org_id = str(uuid.uuid4())
    dataset_id = str(uuid.uuid4())
    url = f"{S3_HOST}/images/{dataset_id}/{uuid.uuid4()}"

    with (
        patch(
            "agentic_eval.core.embeddings.feedback_image_guard._dataset_belongs_to_org",
            return_value=False,
        ),
        patch(
            "agentic_eval.core.embeddings.feedback_image_guard._read_own_storage_object_with_content_type",
            return_value=("image/png", _png_bytes()),
        ) as mock_read,
        patch("tfc.utils.storage.upload_image_to_s3") as mock_upload,
    ):
        content = process_feedback_examples_safely(
            mgr,
            [_example(url, dataset_id=dataset_id)],
            inputs=["image_col"],
            feedback_col_name="feedback_comment",
            corrected_label_col_name="feedback_value",
            organization_id=org_id,
        )

    mock_read.assert_not_called()
    mock_upload.assert_not_called()
    assert not any(b.get("type") == "image_url" for b in content)
    assert any(b.get("text") == "[withheld-reference]" for b in content)


@pytest.mark.unit
@pytest.mark.parametrize(
    "bad_suffix",
    ["2/{uid}", "-copy/{uid}", "/nested/{uid}", "/../other/{uid}"],
)
def test_prefix_lookalike_and_traversal_keys_are_withheld(bad_suffix):
    mgr = _make_manager()
    org_id = str(uuid.uuid4())
    dataset_id = str(uuid.uuid4())
    key_tail = bad_suffix.format(uid=uuid.uuid4())
    url = f"{S3_HOST}/images/{dataset_id}{key_tail}"

    with (
        patch(
            "agentic_eval.core.embeddings.feedback_image_guard._dataset_belongs_to_org",
            return_value=True,
        ),
        patch(
            "agentic_eval.core.embeddings.feedback_image_guard._read_own_storage_object_with_content_type",
            return_value=("image/png", _png_bytes()),
        ) as mock_read,
        patch("tfc.utils.storage.upload_image_to_s3") as mock_upload,
    ):
        content = process_feedback_examples_safely(
            mgr,
            [_example(url, dataset_id=dataset_id)],
            inputs=["image_col"],
            feedback_col_name="feedback_comment",
            corrected_label_col_name="feedback_value",
            organization_id=org_id,
        )

    mock_read.assert_not_called()
    mock_upload.assert_not_called()
    assert not any(b.get("type") == "image_url" for b in content)
    assert any(b.get("text") == "[withheld-reference]" for b in content)


@pytest.mark.unit
@pytest.mark.parametrize(
    ("content_type", "payload"),
    [
        ("audio/wav", _wav_bytes()),
        ("image/png", _wav_bytes()),
        ("image/jpeg", _mp3_bytes()),
        ("audio/mpeg", _png_bytes()),
        ("text/plain", b"not an image"),
        ("image/svg+xml", b'<svg xmlns="http://www.w3.org/2000/svg"/>'),
        ("image/png", b"\x89PNG\r\n\x1a\ncorrupt"),
    ],
)
def test_non_image_or_audio_object_is_withheld(content_type, payload):
    mgr = _make_manager()
    org_id = str(uuid.uuid4())
    dataset_id = str(uuid.uuid4())
    url = f"{S3_HOST}/images/{dataset_id}/{uuid.uuid4()}"

    with (
        patch(
            "agentic_eval.core.embeddings.feedback_image_guard._dataset_belongs_to_org",
            return_value=True,
        ),
        patch(
            "agentic_eval.core.embeddings.feedback_image_guard._read_own_storage_object_with_content_type",
            return_value=(content_type, payload),
        ),
        patch("tfc.utils.storage.upload_image_to_s3") as mock_upload,
    ):
        content = process_feedback_examples_safely(
            mgr,
            [_example(url, dataset_id=dataset_id)],
            inputs=["image_col"],
            feedback_col_name="feedback_comment",
            corrected_label_col_name="feedback_value",
            organization_id=org_id,
        )

    mock_upload.assert_not_called()
    assert not any(b.get("type") == "image_url" for b in content)
    assert any(b.get("text") == "[withheld-reference]" for b in content)
