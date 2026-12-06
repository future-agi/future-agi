"""The extension an SDK-uploaded recording's key and URL end in.

It is taken from the uploaded file name only when it is a known audio
extension, so the URL the recording is stored under reads back as its own key.
Names, ids and hosts are synthetic.
"""

import pytest

from simulate.services.alk_simulate_ingestion import (
    _ALK_RECORDING_PREFIX,
    _CONTENT_TYPE_BY_EXT,
    _extension_from_filename,
)
from tfc.utils import storage_client
from tfc.utils.storage_client import extract_object_key, get_object_url

CALL = "6a6a6a6a-6a6a-4a6a-8a6a-6a6a6a6a6a6a"
DIGEST = "0f" * 32
BUCKET = "fi-content-dev"


@pytest.mark.parametrize(
    ("filename", "extension"),
    [
        ("take.wav", "wav"),
        ("take.MP3", "mp3"),
        ("take.flac", "flac"),
        ("take.wav?", "wav"),
        ("take.mp3?x=1", "wav"),
        ("take.wav#1", "wav"),
        ("take.wav%2f", "wav"),
        ("take.exe", "wav"),
        ("take", "wav"),
        ("", "wav"),
        (None, "wav"),
    ],
)
def test_a_recording_key_ends_in_a_known_audio_extension(
    monkeypatch, filename, extension
):
    assert _extension_from_filename(filename) == extension
    assert extension in _CONTENT_TYPE_BY_EXT

    # The key store_alk_recording writes, and the URL it stores for it.
    key: str = f"{_ALK_RECORDING_PREFIX}/{CALL}/combined/{DIGEST}.{extension}"
    monkeypatch.setattr(storage_client, "STORAGE_BACKEND", "minio")
    monkeypatch.setenv("MINIO_URL", "http://localhost:29005")
    assert extract_object_key(get_object_url(BUCKET, key), BUCKET) == key
