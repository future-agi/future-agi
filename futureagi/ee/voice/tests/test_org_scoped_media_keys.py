"""Unit tests verifying org-scoped S3 object keys across recording and audio writers."""

import asyncio
import sys
from io import BytesIO
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from ee.voice.services.types.voice import PersistAudioInput
from simulate.temporal.utils.async_storage import _rehost_object_key_base

ORG_ID = "org-11111111-2222-3333-4444-555555555555"
CALL_ID = "call-9999"


@pytest.mark.unit
class TestOrgScopedMediaKeys:
    def test_async_storage_rehost_key_uses_organization_when_project_omitted(self):
        key = _rehost_object_key_base(
            call_id=CALL_ID,
            url_type="combined",
            project_id=None,
            provider="vapi",
            organization_id=ORG_ID,
        )
        assert key == f"call-recordings/{ORG_ID}/vapi/{CALL_ID}/combined"
        assert "unknown-project" not in key

    def test_livekit_persist_audio_key_includes_organization_id(self, monkeypatch):
        from ee.voice.services.livekit.service import LivekitService

        service = LivekitService.__new__(LivekitService)
        captured: dict[str, str] = {}

        fake_storage = ModuleType("tfc.utils.storage")

        def _fake_upload(audio_data, object_key=None):
            captured["object_key"] = object_key
            return f"https://storage.example/{object_key}"

        fake_storage.upload_audio_to_s3 = _fake_upload
        monkeypatch.setitem(sys.modules, "tfc.utils.storage", fake_storage)

        with patch(
            "simulate.temporal.utils.async_storage.download_audio_from_url_async",
            new=AsyncMock(return_value=b"mp3-bytes"),
        ):
            result = asyncio.run(
                service._persist_audio_to_s3_async(
                    PersistAudioInput(
                        call_id=CALL_ID,
                        audio_url="https://egress.example/raw.mp3",
                        url_type="combined",
                        organization_id=ORG_ID,
                    )
                )
            )

        assert captured["object_key"].startswith(f"call-recordings/{ORG_ID}/{CALL_ID}/")
        assert ORG_ID in result

    def test_vapi_persist_audio_key_includes_organization_id(self):
        from ee.voice.services.vapi_service import VapiService

        service = VapiService.__new__(VapiService)
        captured: dict[str, str] = {}

        def _fake_upload(audio_data, object_key=None):
            captured["object_key"] = object_key
            return f"https://storage.example/{object_key}"

        fake_resp = MagicMock()
        fake_resp.content = b"wav-bytes"
        fake_resp.headers = {"content-type": "audio/wav"}
        fake_resp.raise_for_status = MagicMock()

        with (
            patch(
                "ee.voice.services.vapi_service.requests.get", return_value=fake_resp
            ),
            patch(
                "ee.voice.services.vapi_service.upload_audio_to_s3",
                side_effect=_fake_upload,
            ),
        ):
            result = service.persist_audio_to_s3(
                PersistAudioInput(
                    call_id=CALL_ID,
                    audio_url="https://vapi.example/rec.wav",
                    url_type="combined",
                    organization_id=ORG_ID,
                )
            )

        assert captured["object_key"].startswith(f"call-recordings/{ORG_ID}/{CALL_ID}/")
        assert ORG_ID in result

    def test_conversation_audio_utterance_segments_use_org_scoped_tempaudio_key(
        self, monkeypatch
    ):
        from ee.evals.localizer import conversation_audio

        captured: list[str] = []

        class _FakeSegment:
            def __len__(self):
                return 5000

            def __getitem__(self, _slice):
                return self

            def export(self, buf, format="mp3"):
                buf.write(b"fake-mp3")

        fake_pydub = ModuleType("pydub")
        fake_pydub.AudioSegment = SimpleNamespace(from_file=lambda _bio: _FakeSegment())
        monkeypatch.setitem(sys.modules, "pydub", fake_pydub)

        with (
            patch.object(conversation_audio, "require_ffmpeg"),
            patch.object(
                conversation_audio,
                "upload_audio_to_s3",
                side_effect=lambda _b64, object_key=None: (
                    captured.append(object_key)
                    or f"https://storage.example/{object_key}"
                ),
            ),
        ):
            segments, _, _ = conversation_audio.create_utterance_segments(
                b"raw-audio",
                [
                    {
                        "utterance_id": "u1",
                        "speaker_role": "assistant",
                        "content": "hello",
                        "start_time": 0.0,
                        "end_time": 2.0,
                    }
                ],
                organization_id=ORG_ID,
            )

        assert len(captured) == 1
        assert captured[0].startswith(f"tempaudio/{ORG_ID}/")
        assert ORG_ID in segments["segment_1"]["url"]

    def test_error_localizer_audio_and_image_chunks_use_org_scoped_keys(
        self, monkeypatch
    ):
        from PIL import Image

        from ee.evals.localizer import error_localizer

        audio_keys: list[str] = []
        image_keys: list[str] = []

        class _FakeSegment:
            def __len__(self):
                return 5000

            def __getitem__(self, _slice):
                return self

            def export(self, buf, format="mp3"):
                buf.write(b"fake-mp3")

        fake_pydub = ModuleType("pydub")
        fake_pydub.AudioSegment = SimpleNamespace(from_file=lambda _bio: _FakeSegment())
        monkeypatch.setitem(sys.modules, "pydub", fake_pydub)

        img_buf = BytesIO()
        Image.new("RGB", (64, 64), color="white").save(img_buf, format="JPEG")
        img_bytes = img_buf.getvalue()

        with (
            patch.object(error_localizer, "require_ffmpeg"),
            patch.object(
                error_localizer,
                "upload_audio_to_s3",
                side_effect=lambda _b64, object_key=None: (
                    audio_keys.append(object_key)
                    or f"https://storage.example/{object_key}"
                ),
            ),
            patch.object(
                error_localizer,
                "image_bytes_from_url_or_base64",
                return_value=img_bytes,
            ),
            patch.object(
                error_localizer,
                "upload_image_to_s3",
                side_effect=lambda _b64, object_key=None: (
                    image_keys.append(object_key)
                    or f"https://storage.example/{object_key}"
                ),
            ),
        ):
            error_localizer._create_audio_segments(b"raw-audio", organization_id=ORG_ID)
            error_localizer._create_overlapping_patches(
                "https://example.test/img.jpg", organization_id=ORG_ID
            )

        assert audio_keys and all(
            k.startswith(f"tempaudio/{ORG_ID}/") for k in audio_keys
        )
        assert image_keys and all(
            k.startswith(f"tempcust/{ORG_ID}/") for k in image_keys
        )
