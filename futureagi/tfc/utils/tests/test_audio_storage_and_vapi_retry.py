"""Regression tests for own-storage audio probing, Opus metadata, dataset audio org scoping, and Vapi Retry-After."""

from __future__ import annotations

import base64
import inspect
import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
import requests

from model_hub.views.develop_dataset import (
    AddDataRowsView,
    DatatypeConverter,
    UpdateCellValueView,
)
from simulate.services.alk_simulate_ingestion import (
    _CONTENT_TYPE_BY_EXT,
    _extension_from_filename,
)
from simulate.services.hosted_harness_ingestion import (
    _normalized_artifact_content_type,
)
from tfc.utils import storage
from tracer.services.observability_providers import (
    VAPI_RETRY_AFTER_CAP_SECONDS,
    ObservabilityService,
    _vapi_retry_after_seconds,
)
from tracer.utils.vapi_recording import (
    VAPI_RETRY_AFTER_CAP_SECONDS as RECORDING_RETRY_AFTER_CAP,
)
from tracer.utils.vapi_recording import (
    VapiRateLimitError,
    VapiRecordingService,
)


def _ogg_opus_header() -> bytes:
    return b"OggS\x00\x02" + b"\x00" * 22 + b"OpusHead\x01\x01\x38\x01\x80\xbb\x00\x00"


# ---------------------------------------------------------------------------
# Own-bucket audio read probes bytes instead of trusting .mp3 key extension
# ---------------------------------------------------------------------------


def test_read_own_storage_audio_probes_bytes_and_converts_misnamed_mp3_key():
    fake_wav_bytes = b"RIFF\x24\x00\x00\x00WAVEfmt "
    converted_mp3 = b"ID3-converted-mp3"
    org_id = str(uuid.uuid4())
    url = f"https://storage.example/bucket/tempaudio/{org_id}/clip.mp3"

    with (
        patch.object(
            storage, "_read_own_storage_object", return_value=fake_wav_bytes
        ) as mock_read,
        patch.object(storage, "_is_mp3_bytes", return_value=False) as mock_probe,
        patch.object(
            storage, "convert_to_mp3", return_value=(converted_mp3, "mp3")
        ) as mock_convert,
    ):
        result = storage.read_own_storage_audio(url, "bucket", organization_id=org_id)

    assert result == converted_mp3
    mock_read.assert_called_once_with(url, "bucket", organization_id=org_id)
    mock_probe.assert_called_once_with(fake_wav_bytes)
    mock_convert.assert_called_once_with(fake_wav_bytes)


def test_read_own_storage_audio_skips_conversion_when_probed_as_mp3():
    mp3_bytes = b"ID3-valid-mp3"
    org_id = str(uuid.uuid4())
    url = f"https://storage.example/bucket/tempaudio/{org_id}/clip.bin"

    with (
        patch.object(storage, "_read_own_storage_object", return_value=mp3_bytes),
        patch.object(storage, "_is_mp3_bytes", return_value=True),
        patch.object(storage, "convert_to_mp3") as mock_convert,
    ):
        result = storage.read_own_storage_audio(url, "bucket", organization_id=org_id)

    assert result == mp3_bytes
    mock_convert.assert_not_called()


# ---------------------------------------------------------------------------
# Opus audio keeps .opus extension and audio/opus content type
# ---------------------------------------------------------------------------


def test_opus_format_mime_and_extension_mappings():
    assert storage._FORMAT_TO_MIME["opus"] == "audio/opus"
    assert storage._ext_from_mime("audio/opus") == "opus"
    assert _CONTENT_TYPE_BY_EXT["opus"] == "audio/opus"
    assert _extension_from_filename("recording.opus") == "opus"
    assert _extension_from_filename(None, header=_ogg_opus_header()) == "opus"
    assert (
        _normalized_artifact_content_type(
            kind="recording_combined",
            supplied="application/octet-stream",
            header=_ogg_opus_header(),
        )
        == "audio/opus"
    )


def test_detect_audio_format_identifies_ogg_opus_bytes():
    fake_proc = MagicMock()
    fake_proc.returncode = 0
    fake_proc.communicate.return_value = (
        b"",
        b"Input #0, ogg, from 'pipe:':\n  Stream #0:0: Audio: opus, 48000 Hz, mono\n",
    )

    with (
        patch.object(storage, "require_ffmpeg"),
        patch.object(storage.subprocess, "Popen", return_value=fake_proc),
    ):
        assert storage.detect_audio_format(_ogg_opus_header()) == "opus"


def test_upload_audio_to_s3_preserves_opus_extension_and_content_type():
    put_calls: list[dict] = []

    class FakeClient:
        def put_object(self, **kwargs):
            put_calls.append(kwargs)

        def get_object_url(self, bucket, key):
            return f"https://storage.example/{bucket}/{key}"

    with (
        patch.object(storage, "detect_audio_format", return_value="opus"),
        patch.object(storage, "get_storage_client", return_value=FakeClient()),
        patch.object(storage, "ensure_bucket"),
    ):
        url = storage.upload_audio_to_s3(_ogg_opus_header())

    assert len(put_calls) == 1
    assert put_calls[0]["object_name"].endswith(".opus")
    assert put_calls[0]["content_type"] == "audio/opus"
    assert url.endswith(".opus")


# ---------------------------------------------------------------------------
# Dataset audio duration reads enforce verified dataset organization
# ---------------------------------------------------------------------------


def test_upload_audio_to_s3_duration_uses_own_storage_read_with_org_id():
    org_id = str(uuid.uuid4())
    url = f"https://storage.example/{storage.UPLOAD_BUCKET_NAME}/tempaudio/{org_id}/clip.mp3"

    with (
        patch.object(storage, "is_own_storage_url", return_value=True),
        patch.object(
            storage, "_read_own_storage_object", return_value=b"audio-bytes"
        ) as mock_read,
        patch.object(storage, "get_audio_duration", return_value=2.5),
        patch.object(storage, "download_audio_from_url") as mock_http_dl,
    ):
        returned_url, duration = storage.upload_audio_to_s3_duration(url, org_id=org_id)

    assert returned_url == url
    assert duration == 2.5
    mock_read.assert_called_once_with(
        url, storage.UPLOAD_BUCKET_NAME, organization_id=org_id
    )
    mock_http_dl.assert_not_called()


@pytest.mark.parametrize(
    ("arguments", "properties"),
    [
        ({}, {"source": "dataset_audio"}),
        ({"newly_counted": True}, {"source": "dataset_audio", "newly_counted": True}),
    ],
    ids=["file-import", "edited-in-the-table"],
)
def test_stored_audio_says_whether_earlier_releases_counted_it(arguments, properties):
    pytest.importorskip("ee.usage.services.emitter")
    decoder = MagicMock()
    decoder.open.return_value = MagicMock(duration=2_000_000)

    with (
        patch.object(storage, "av", decoder),
        patch.object(storage, "detect_audio_format", return_value="mp3"),
        patch.object(storage, "get_storage_client") as client,
        patch.object(storage, "ensure_bucket"),
        patch("ee.usage.services.emitter.emit") as emit,
    ):
        _url, duration = storage.upload_audio_to_s3_duration(
            base64.b64encode(b"ID3-audio").decode(),
            object_key="audio/clip.mp3",
            org_id=str(uuid.uuid4()),
            **arguments,
        )

    assert duration == 2.0
    client.return_value.put_object.assert_called_once()
    sent = [call.args[0] for call in emit.call_args_list]
    assert [(event.event_type, event.amount, event.properties) for event in sent] == [
        ("observe_add", 9, properties)
    ]


def test_add_rows_reads_audio_as_the_dataset_org_and_says_it_is_newly_counted():
    org_id = uuid.uuid4()
    column = SimpleNamespace(name="clip", data_type="audio")

    with patch(
        "model_hub.views.develop_dataset.upload_audio_to_s3_duration",
        return_value=("https://storage.example/audio/clip.mp3", 1.5),
    ) as mock_upload:
        [(_column, value, _infos, metadata)] = AddDataRowsView._prepare_row_cells(
            SimpleNamespace(organization_id=org_id),
            str(uuid.uuid4()),
            [column],
            {"cells": [{"column_name": "clip", "value": "data:audio/mp3;base64,QQ=="}]},
        )

    assert value == "https://storage.example/audio/clip.mp3"
    assert metadata == {"audio_duration_seconds": 1.5}
    assert mock_upload.call_args.kwargs["org_id"] == org_id
    assert mock_upload.call_args.kwargs["newly_counted"] is True


@pytest.mark.parametrize(
    ("arguments", "counted"),
    [({}, [("observe_add", 9)]), ({"count_storage": False}, [])],
    ids=["file-import", "edited-in-the-table"],
)
def test_stored_audio_counts_as_storage_unless_the_caller_says_no(arguments, counted):
    pytest.importorskip("ee.usage.services.emitter")
    decoder = MagicMock()
    decoder.open.return_value = MagicMock(duration=2_000_000)

    with (
        patch.object(storage, "av", decoder),
        patch.object(storage, "detect_audio_format", return_value="mp3"),
        patch.object(storage, "get_storage_client") as client,
        patch.object(storage, "ensure_bucket"),
        patch("ee.usage.services.emitter.emit") as emit,
    ):
        _url, duration = storage.upload_audio_to_s3_duration(
            base64.b64encode(b"ID3-audio").decode(),
            object_key="audio/clip.mp3",
            org_id=str(uuid.uuid4()),
            **arguments,
        )

    assert duration == 2.0
    client.return_value.put_object.assert_called_once()
    sent = [call.args[0] for call in emit.call_args_list]
    assert [(event.event_type, event.amount) for event in sent] == counted


def test_datatype_converter_audio_passes_dataset_org_for_null_dataset_cell():
    dataset_id = uuid.uuid4()
    org_id = uuid.uuid4()
    legacy_cell = SimpleNamespace(
        value="https://storage.example/fi-customer-data-dev/audio/clip.mp3",
        dataset=None,
        column_metadata={},
    )

    converter = DatatypeConverter(
        "audio", dataset_id=dataset_id, organization_id=org_id
    )

    with (
        patch("model_hub.views.develop_dataset.validate_file_url"),
        patch(
            "model_hub.views.develop_dataset.upload_audio_to_s3_duration",
            return_value=(legacy_cell.value, 3.0),
        ) as mock_upload,
    ):
        audio_url, meta = converter._convert_cell_to_audio(legacy_cell)

    assert audio_url == legacy_cell.value
    assert meta == {}
    assert mock_upload.call_args.kwargs["org_id"] == org_id
    assert mock_upload.call_args.kwargs["newly_counted"] is True


def test_update_cell_value_view_passes_verified_dataset_org_for_null_dataset_cell():
    dataset_id = uuid.uuid4()
    org_id = uuid.uuid4()
    row_id = uuid.uuid4()
    col_id = uuid.uuid4()
    audio_url = "https://storage.example/fi-customer-data-dev/audio/clip.mp3"

    legacy_cell = MagicMock()
    legacy_cell.dataset = None
    legacy_cell.dataset_id = None
    legacy_cell.value = ""
    legacy_cell.value_infos = "{}"
    legacy_cell.column_metadata = {}
    legacy_cell.column = SimpleNamespace(
        id=col_id,
        data_type="audio",
    )

    request = SimpleNamespace(
        validated_data={
            "row_id": str(row_id),
            "column_id": str(col_id),
            "new_value": audio_url,
        },
        FILES={},
        organization=SimpleNamespace(id=org_id),
        user=SimpleNamespace(id=uuid.uuid4()),
    )

    qs = MagicMock()
    qs.filter.return_value.values_list.return_value.first.return_value = (
        dataset_id,
        org_id,
    )
    cell_qs = MagicMock()
    cell_qs.filter.return_value.order_by.return_value.__getitem__.return_value = [
        legacy_cell
    ]

    view = UpdateCellValueView()
    with (
        patch(
            "model_hub.views.develop_dataset._request_dataset_queryset",
            return_value=qs,
        ),
        patch(
            "model_hub.views.develop_dataset.Cell.objects.select_related",
            return_value=cell_qs,
        ),
        patch(
            "model_hub.services.dataset_validators.validate_column_is_editable",
            return_value=(True, None),
        ),
        # This dataset declares no schema that could refuse the edit.
        patch("model_hub.views.develop_dataset.cell_edit_refusal", return_value=None),
        patch(
            "model_hub.views.develop_dataset.upload_audio_to_s3_duration",
            return_value=(audio_url, 4.2),
        ) as mock_upload,
        patch("model_hub.views.develop_dataset.Row.objects.filter"),
        patch("model_hub.views.develop_dataset.Dataset.objects.filter"),
        patch("model_hub.views.develop_dataset.mark_dataset_updated") as mark_updated,
    ):
        response = inspect.unwrap(view.post)(view, request, str(dataset_id))

    assert response.status_code == 200
    # An old cell without a dataset link moves the dataset's Updated time too.
    mark_updated.assert_called_once_with(dataset_id)
    assert mock_upload.call_args.kwargs["org_id"] == org_id
    assert mock_upload.call_args.kwargs["newly_counted"] is True


# ---------------------------------------------------------------------------
# Vapi result reads honour Retry-After on 429 responses
# ---------------------------------------------------------------------------


def _fake_response(status_code: int, *, headers: dict | None = None, payload=None):
    resp = MagicMock(spec=requests.Response)
    resp.status_code = status_code
    resp.headers = headers or {}
    resp.json.return_value = payload if payload is not None else []
    if status_code >= 400:
        resp.raise_for_status.side_effect = requests.HTTPError(response=resp)
    else:
        resp.raise_for_status.return_value = None
    return resp


def test_vapi_retry_after_parser_handles_valid_capped_and_invalid_values():
    assert (
        _vapi_retry_after_seconds(_fake_response(429, headers={"Retry-After": "4"}))
        == 4.0
    )
    assert (
        _vapi_retry_after_seconds(_fake_response(429, headers={"Retry-After": "9999"}))
        == VAPI_RETRY_AFTER_CAP_SECONDS
    )
    assert (
        _vapi_retry_after_seconds(_fake_response(429, headers={"Retry-After": "-2"}))
        is None
    )
    assert (
        _vapi_retry_after_seconds(_fake_response(429, headers={"Retry-After": "abc"}))
        is None
    )
    assert (
        _vapi_retry_after_seconds(_fake_response(429, headers={"Retry-After": "nan"}))
        is None
    )
    assert (
        _vapi_retry_after_seconds(_fake_response(429, headers={"Retry-After": "inf"}))
        is None
    )
    assert _vapi_retry_after_seconds(_fake_response(429, headers={})) is None


def test_fetch_vapi_logs_honours_retry_after_header_on_429():
    provider = SimpleNamespace(id=uuid.uuid4())
    config = SimpleNamespace(api_key="vapi-key", assistant_id="asst-1")
    rate_limited = _fake_response(429, headers={"Retry-After": "4"})
    ok = _fake_response(
        200, payload=[{"id": "call-1", "updatedAt": "2026-12-15T00:00:00Z"}]
    )
    sleeps: list[float] = []

    with (
        patch(
            "tracer.services.observability_providers.requests.get",
            side_effect=[rate_limited, ok],
        ) as mock_get,
        patch(
            "tracer.services.observability_providers._sleep",
            side_effect=sleeps.append,
        ),
    ):
        logs = ObservabilityService._fetch_vapi_logs(provider, config)

    assert len(logs) == 1
    assert logs[0]["id"] == "call-1"
    assert mock_get.call_count == 2
    assert sleeps == [4.0]


def test_fetch_vapi_logs_caps_retry_after_and_falls_back_when_absent():
    provider = SimpleNamespace(id=uuid.uuid4())
    config = SimpleNamespace(api_key="vapi-key", assistant_id="asst-1")
    huge = _fake_response(429, headers={"Retry-After": "9999"})
    no_header = _fake_response(429, headers={})
    ok = _fake_response(200, payload=[{"id": "call-2"}])
    sleeps: list[float] = []

    with (
        patch(
            "tracer.services.observability_providers.requests.get",
            side_effect=[huge, no_header, ok],
        ),
        patch(
            "tracer.services.observability_providers._sleep",
            side_effect=sleeps.append,
        ),
    ):
        logs = ObservabilityService._fetch_vapi_logs(provider, config)

    assert logs == [{"id": "call-2"}]
    assert sleeps == [VAPI_RETRY_AFTER_CAP_SECONDS, 2]


def test_vapi_recording_429_attaches_capped_retry_after():
    resp = SimpleNamespace(status_code=429, headers={"Retry-After": "12"})
    with pytest.raises(VapiRateLimitError) as exc_info:
        VapiRecordingService._raise_for_artifact_response(resp, "call-1", "mono")
    assert exc_info.value.retry_after == 12.0

    capped = SimpleNamespace(status_code=429, headers={"Retry-After": "9999"})
    with pytest.raises(VapiRateLimitError) as exc_info_capped:
        VapiRecordingService._raise_for_artifact_response(capped, "call-1", "mono")
    assert exc_info_capped.value.retry_after == RECORDING_RETRY_AFTER_CAP
