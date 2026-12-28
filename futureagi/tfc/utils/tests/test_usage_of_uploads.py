"""An upload reports its bytes under the id that its caller gives.

``emit`` keeps an event that Redis does not take only when it has one. The
uploads run in requests, in tasks and in their threads, so only the caller knows
whether anything runs the upload again. No storage is reached.
"""

import base64
from unittest.mock import MagicMock, patch

import pytest

from tfc.utils import storage

pytestmark = pytest.mark.requires_ee

ORG = "33333333-3333-4333-8333-333333333333"
PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAA"
    "AABJRU5ErkJggg=="
)
PNG_URI = "data:image/png;base64," + base64.b64encode(PNG).decode()
VIDEO = b"synthetic video"


@pytest.fixture
def events(monkeypatch):
    seen: list = []
    decoder = MagicMock()
    decoder.open.return_value.duration = 1_250_000
    monkeypatch.setattr("ee.usage.services.emitter.emit", seen.append)
    with (
        patch.object(storage, "get_storage_client", return_value=MagicMock()),
        patch.object(storage, "ensure_bucket"),
        patch.object(storage, "get_object_url", return_value="https://storage.test/1"),
        # These need ffmpeg or PyAV, which not every backend image has.
        patch.object(storage, "detect_audio_format", return_value="wav"),
        patch.object(storage, "get_audio_duration", return_value=1.25),
        patch.object(storage, "av", decoder),
        patch.object(storage, "_ensure_min_duration", lambda data, _seconds: data),
    ):
        yield seen


def _image(**given):
    storage.upload_image_to_s3(PNG_URI, org_id=ORG, **given)


def _document(**given):
    storage.upload_document_to_s3(
        "data:application/pdf;base64," + base64.b64encode(b"%PDF-1.4").decode(),
        org_id=ORG,
        **given,
    )


def _audio(**given):
    storage.upload_audio_to_s3(b"synthetic audio", org_id=ORG, **given)


def _audio_with_its_length(**given):
    sound = "data:audio/wav;base64," + base64.b64encode(b"synthetic audio").decode()
    storage.upload_audio_to_s3_duration(sound, org_id=ORG, **given)


def _video(**given):
    storage.upload_video_to_s3(VIDEO, org_id=ORG, **given)


def _video_with_a_picture(**given):
    with patch.object(storage, "extract_video_thumbnail", return_value=b"picture"):
        storage.upload_video_to_s3(VIDEO, thumbnail=True, org_id=ORG, **given)


def _video_whose_picture_fails(**given):
    with patch.object(storage, "extract_video_thumbnail", side_effect=OSError("no")):
        storage.upload_video_to_s3(VIDEO, thumbnail=True, org_id=ORG, **given)


@pytest.mark.parametrize(
    "upload",
    [
        _image,
        _document,
        _audio,
        _audio_with_its_length,
        _video,
        _video_with_a_picture,
        _video_whose_picture_fails,
    ],
    ids=lambda upload: upload.__name__.strip("_"),
)
def test_the_event_has_the_id_of_the_caller_and_none_without(upload, events):
    given = "6f1f2a34-0b1c-4a52-9d6e-2f1f6f0c9d11"
    upload(usage_event_id=given)
    upload()
    with_id, without = events
    assert with_id.event_id == given
    assert with_id.amount == without.amount > 0
    # Without one the event is handled as before: a new id that nobody gave.
    assert "event_id" not in without.model_fields_set
