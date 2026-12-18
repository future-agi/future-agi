"""Generated keys of uploaded media sit under the uploading organization.

The collector stores a span's inline images, audio and video with the image,
audio and video writers here; each generated key is
``tempcust/<organization id>/<uuid4>.<ext>`` when the organization is known,
so a reader can tell whose object it is from the key alone. No storage is
reached: the client is a stand-in that records what was put.
"""

import base64
import io
import re
import uuid
from unittest.mock import MagicMock, patch

import pytest
from PIL import Image

from tfc.utils import storage

ORG = "33333333-3333-4333-8333-333333333333"
_UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}"


def _url(bucket: str, key: str) -> str:
    return f"https://storage.test/{bucket}/{key}"


def _png_data_uri() -> str:
    buffer: io.BytesIO = io.BytesIO()
    Image.new("RGB", (2, 2), "red").save(buffer, format="PNG")
    return "data:image/png;base64," + base64.b64encode(buffer.getvalue()).decode()


def _assert_key(key: str, prefix: str, extension: str) -> None:
    pattern: str = rf"{re.escape(prefix)}/{_UUID}\.{extension}"
    assert re.fullmatch(pattern, key), key


@pytest.fixture
def client(settings):
    """A storage client stand-in; its put_object calls name the keys."""
    settings.USAGE_EVENTS_ENABLED = False
    stand_in: MagicMock = MagicMock()
    with (
        patch.object(storage, "get_storage_client", return_value=stand_in),
        patch.object(storage, "ensure_bucket"),
        patch.object(storage, "get_object_url", side_effect=_url),
    ):
        yield stand_in


def _keys(client: MagicMock) -> list[str]:
    return [call.kwargs["object_name"] for call in client.put_object.call_args_list]


class TestImage:
    def test_a_key_is_generated_under_the_organization(self, client):
        url: str = storage.upload_image_to_s3(_png_data_uri(), org_id=ORG)

        (key,) = _keys(client)
        _assert_key(key, f"tempcust/{ORG}", "png")
        assert url == _url(storage.UPLOAD_BUCKET_NAME, key)

    def test_an_organization_given_as_a_uuid_names_the_same_prefix(self, client):
        storage.upload_image_to_s3(_png_data_uri(), org_id=uuid.UUID(ORG))

        (key,) = _keys(client)
        _assert_key(key, f"tempcust/{ORG}", "png")

    def test_without_an_organization_the_key_is_as_before(self, client):
        storage.upload_image_to_s3(_png_data_uri())

        (key,) = _keys(client)
        _assert_key(key, "tempcust", "png")

    def test_a_prefix_the_caller_names_is_kept(self, client):
        storage.upload_image_to_s3(
            _png_data_uri(), org_id=ORG, key_prefix=storage.upload_key_prefix(ORG)
        )
        storage.upload_image_to_s3(_png_data_uri(), org_id=ORG, key_prefix="other")

        first, second = _keys(client)
        _assert_key(first, f"tempcust/{ORG}", "png")
        _assert_key(second, "other", "png")

    def test_a_key_the_caller_gives_is_kept(self, client):
        storage.upload_image_to_s3(
            _png_data_uri(), org_id=ORG, object_key="images/given.png"
        )

        assert _keys(client) == ["images/given.png"]


class TestAudio:
    def test_a_key_is_generated_under_the_organization(self, client):
        with patch.object(storage, "detect_audio_format", return_value="mp3"):
            url: str = storage.upload_audio_to_s3({"bytes": b"ID3 audio"}, org_id=ORG)

        (key,) = _keys(client)
        _assert_key(key, f"tempcust/{ORG}", "mp3")
        assert url == _url(storage.UPLOAD_BUCKET_NAME, key)

    def test_without_an_organization_the_key_is_as_before(self, client):
        with patch.object(storage, "detect_audio_format", return_value="mp3"):
            storage.upload_audio_to_s3({"bytes": b"ID3 audio"})

        (key,) = _keys(client)
        _assert_key(key, "tempcust", "mp3")

    def test_a_key_the_caller_gives_is_kept(self, client):
        with patch.object(storage, "detect_audio_format", return_value="mp3"):
            storage.upload_audio_to_s3(
                {"bytes": b"ID3 audio"}, object_key="call-recordings/p/a.mp3"
            )

        assert _keys(client) == ["call-recordings/p/a.mp3"]


class TestVideo:
    def test_the_video_and_its_thumbnail_are_under_the_organization(self, client):
        with patch.object(storage, "extract_video_thumbnail", return_value=b"jpeg"):
            url, thumbnail_url = storage.upload_video_to_s3(
                b"video-bytes", thumbnail=True, org_id=ORG
            )

        video_key, thumbnail_key = _keys(client)
        _assert_key(video_key, f"tempcust/{ORG}", "mp4")
        _assert_key(thumbnail_key, f"tempcust/{ORG}", "jpg")
        assert url == _url(storage.UPLOAD_BUCKET_NAME, video_key)
        assert thumbnail_url == _url(storage.UPLOAD_BUCKET_NAME, thumbnail_key)

    def test_without_an_organization_the_keys_are_as_before(self, client):
        with patch.object(storage, "extract_video_thumbnail", return_value=b"jpeg"):
            storage.upload_video_to_s3(b"video-bytes", thumbnail=True)

        video_key, thumbnail_key = _keys(client)
        _assert_key(video_key, "tempcust", "mp4")
        _assert_key(thumbnail_key, "tempcust", "jpg")


def test_the_collector_stores_span_media_under_the_spans_organization(client):
    from tracer.utils.otel import upload_content_to_s3

    with (
        patch.object(storage, "detect_audio_format", return_value="mp3"),
        patch.object(storage, "extract_video_thumbnail", return_value=b"jpeg"),
    ):
        upload_content_to_s3(_png_data_uri(), "image", org_id=ORG)
        audio: str = "data:audio/mpeg;base64," + base64.b64encode(b"ID3 audio").decode()
        upload_content_to_s3(audio, "audio", org_id=ORG)
        upload_content_to_s3(b"video-bytes", "video", org_id=ORG)

    keys: list[str] = _keys(client)
    assert len(keys) == 4
    for key, extension in zip(keys, ("png", "mp3", "mp4", "jpg"), strict=True):
        _assert_key(key, f"tempcust/{ORG}", extension)
