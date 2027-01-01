"""Regression tests for Track B: PDF/Document, Image, Images, Audio media pipeline & UpdateCellValueView."""

import base64
import inspect
import io
import json
import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from PIL import Image
from rest_framework import status

from model_hub.models.choices import (
    CellStatus,
    DataTypeChoices,
    determine_data_type,
    is_audio_url,
    is_document_url,
    is_image_url,
)
from model_hub.services import dataset_cell_media
from model_hub.views.develop_dataset import (
    AddDataRowsView,
    AddRowsFromFile,
    DatatypeConverter,
    UpdateCellValueView,
    UpdateColumnTypeView,
    _extract_document_name,
    _parse_boolean_value,
    _parse_exact_integer_value,
    _parse_finite_float_value,
)
from model_hub.views.utils.utils import validate_file_url
from tfc.settings.settings import UPLOAD_BUCKET_NAME
from tfc.utils import storage
from tfc.utils.ssrf_guard import SsrfResponse


def _png_data_uri() -> str:
    buf = io.BytesIO()
    Image.new("RGB", (2, 2), "blue").save(buf, format="PNG")
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode("ascii")


def _pdf_data_uri(name: str | None = None, mime: str = "application/pdf") -> str:
    payload = base64.b64encode(b"%PDF-1.4\n%%EOF\n").decode("ascii")
    name_part = f";name={name}" if name else ""
    return f"data:{mime}{name_part};base64,{payload}"


def _docx_data_uri() -> str:
    payload = base64.b64encode(b"PK\x03\x04dummy-docx").decode("ascii")
    return (
        "data:application/vnd.openxmlformats-officedocument."
        f"wordprocessingml.document;base64,{payload}"
    )


class TestStorageDocumentAndExtensions:
    def test_upload_document_appends_extension_to_extensionless_object_key(self):
        client = MagicMock()
        with (
            patch.object(storage, "get_storage_client", return_value=client),
            patch.object(storage, "ensure_bucket"),
            patch.object(
                storage,
                "get_object_url",
                side_effect=lambda b, k: f"https://storage.test/{b}/{k}",
            ),
        ):
            pdf_url = storage.upload_document_to_s3(
                _pdf_data_uri(), object_key="documents/ds-1/abc123"
            )
            docx_url = storage.upload_document_to_s3(
                _docx_data_uri(), object_key="documents/ds-1/def456"
            )
            kept_url = storage.upload_document_to_s3(
                _pdf_data_uri(), object_key="documents/ds-1/already.pdf"
            )

        assert pdf_url.endswith("/documents/ds-1/abc123.pdf")
        assert docx_url.endswith("/documents/ds-1/def456.docx")
        assert kept_url.endswith("/documents/ds-1/already.pdf")

    def test_upload_image_and_audio_append_extension_to_extensionless_object_key(self):
        client = MagicMock()
        fake_container = MagicMock()
        fake_container.duration = 2_000_000
        with (
            patch.object(storage, "get_storage_client", return_value=client),
            patch.object(storage, "ensure_bucket"),
            patch.object(
                storage,
                "get_object_url",
                side_effect=lambda b, k: f"https://storage.test/{b}/{k}",
            ),
            patch.object(
                storage, "av", MagicMock(open=MagicMock(return_value=fake_container))
            ),
            patch.object(storage, "detect_audio_format", return_value="mp3"),
        ):
            img_url = storage.upload_image_to_s3(
                _png_data_uri(), object_key="images/ds-1/img1"
            )
            audio_url, _dur = storage.upload_audio_to_s3_duration(
                "data:audio/mpeg;base64,"
                + base64.b64encode(b"ID3audio").decode("ascii"),
                object_key="audio/ds-1/aud1",
            )
            audio_plain_url = storage.upload_audio_to_s3(
                "data:audio/mpeg;base64,"
                + base64.b64encode(b"ID3audio").decode("ascii"),
                object_key="audio/ds-1/aud2",
            )

        assert img_url.endswith("/images/ds-1/img1.png")
        assert audio_url.endswith("/audio/ds-1/aud1.mp3")
        assert audio_plain_url.endswith("/audio/ds-1/aud2.mp3")

    def test_download_document_magic_bytes_override_octet_stream(self):
        fake_resp = SsrfResponse(
            status_code=200,
            headers={"Content-Type": "application/octet-stream"},
            content=b"%PDF-1.4\nbody\n%%EOF\n",
            final_url="https://cdn.example.com/files/doc",
        )
        client = MagicMock()
        with (
            patch.object(storage, "_ssrf_safe_get", return_value=fake_resp),
            patch.object(storage, "get_storage_client", return_value=client),
            patch.object(storage, "ensure_bucket"),
            patch.object(
                storage,
                "get_object_url",
                side_effect=lambda b, k: f"https://storage.test/{b}/{k}",
            ),
        ):
            url = storage.upload_document_to_s3(
                "https://cdn.example.com/files/doc",
                object_key="documents/ds-1/doc1",
            )

        assert url.endswith("/documents/ds-1/doc1.pdf")
        assert client.put_object.call_args.kwargs["content_type"] == "application/pdf"

    def test_upload_document_normalizes_mime_and_does_not_mask_invalid_file_type(self):
        client = MagicMock()
        with (
            patch.object(storage, "get_storage_client", return_value=client),
            patch.object(storage, "ensure_bucket"),
            patch.object(
                storage,
                "get_object_url",
                side_effect=lambda b, k: f"https://storage.test/{b}/{k}",
            ),
        ):
            # Mixed-case MIME succeeds
            url = storage.upload_document_to_s3(
                _pdf_data_uri(mime="Application/PDF"),
                object_key="documents/ds-1/mixed",
            )
            assert url.endswith("/documents/ds-1/mixed.pdf")

        # Unsupported MIME raises INVALID_FILE_TYPE, not INVALID_BASE64_STRING
        with pytest.raises(ValueError, match="not supported"):
            storage.upload_document_to_s3(
                "data:application/x-msdownload;base64,"
                + base64.b64encode(b"MZ").decode("ascii"),
                object_key="documents/ds-1/bad",
            )

    def test_upload_document_enforces_max_size_on_base64(self, monkeypatch):
        monkeypatch.setattr(storage, "MAX_DOCUMENT_FILE_SIZE", 8)
        with pytest.raises(ValueError, match="maximum size"):
            storage.upload_document_to_s3(
                "data:application/pdf;base64,"
                + base64.b64encode(b"%PDF-1.4-too-large").decode("ascii"),
                object_key="documents/ds-1/big",
            )

    def test_upload_document_rejects_text_spoofed_as_pdf(self):
        with pytest.raises(ValueError, match="not supported"):
            storage.upload_document_to_s3(
                "data:application/pdf;name=fake.pdf;base64,"
                + base64.b64encode(b"plain text disguised as pdf").decode("ascii"),
                object_key="documents/ds-1/fake",
            )

    def test_upload_audio_wav_and_mp3_without_av_extra(self):
        import wave

        from tfc.utils.lazy_extras import _MissingExtra

        buf = io.BytesIO()
        with wave.open(buf, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(8000)
            wf.writeframes(b"\x00\x00" * 4000)

        with (
            patch.object(storage, "av", _MissingExtra("av", "audio")),
            patch.object(storage, "get_storage_client", return_value=MagicMock()),
            patch.object(storage, "ensure_bucket"),
            patch.object(
                storage,
                "get_object_url",
                side_effect=lambda bucket, key: f"https://storage.test/{bucket}/{key}",
            ),
        ):
            wav_url, wav_dur = storage.upload_audio_to_s3_duration(
                "data:audio/wav;base64,"
                + base64.b64encode(buf.getvalue()).decode("ascii"),
                object_key="audio/ds-1/clip1",
            )
            mp3_url, mp3_dur = storage.upload_audio_to_s3_duration(
                "data:audio/mpeg;base64,"
                + base64.b64encode(b"ID3audio-payload").decode("ascii"),
                object_key="audio/ds-1/clip2",
            )

        assert wav_url.endswith("/audio/ds-1/clip1.wav")
        assert wav_dur == pytest.approx(0.5, abs=0.01)
        assert mp3_url.endswith("/audio/ds-1/clip2.mp3")
        assert mp3_dur is None


class TestDatasetCellMediaCleanup:
    def test_bucket_is_upload_bucket_and_records_extended_keys(self):
        assert dataset_cell_media.BUCKET == UPLOAD_BUCKET_NAME
        uploaded: list[tuple[str, str]] = []

        def fake_doc_upload(value, bucket_name, object_key):
            assert bucket_name == UPLOAD_BUCKET_NAME
            return f"https://storage.test/{bucket_name}/{object_key}.pdf"

        def fake_audio_upload(value, bucket_name, object_key, duration_seconds=None):
            assert bucket_name == UPLOAD_BUCKET_NAME
            return f"https://storage.test/{bucket_name}/{object_key}.mp3", 1.5

        doc_url, infos = dataset_cell_media.store_document(
            _pdf_data_uri("report.pdf"),
            "ds-1",
            "report.pdf",
            upload=fake_doc_upload,
            uploaded=uploaded,
        )
        audio_url, _ = dataset_cell_media.store_audio(
            "data:audio/mpeg;base64,SUQz",
            "ds-1",
            upload=fake_audio_upload,
            uploaded=uploaded,
        )

        assert infos["document_name"] == "report.pdf"
        assert doc_url.endswith(".pdf")
        assert audio_url.endswith(".mp3")
        assert len(uploaded) == 2
        assert uploaded[0][0] == UPLOAD_BUCKET_NAME
        assert uploaded[0][1].endswith(".pdf")
        assert uploaded[1][0] == UPLOAD_BUCKET_NAME
        assert uploaded[1][1].endswith(".mp3")

        # Pass-through URLs must NOT be recorded for discard
        passthrough: list[tuple[str, str]] = []
        dataset_cell_media.store_document(
            "https://storage.test/bucket/documents/ds-1/existing.pdf",
            "ds-1",
            "existing.pdf",
            upload=lambda v, **_kw: v,
            uploaded=passthrough,
        )
        assert passthrough == []


class TestValidateFileUrlDocumentContentTypes:
    def test_accepts_extensionless_pdf_via_content_type(self, monkeypatch):
        monkeypatch.setattr(
            "model_hub.views.utils.utils.safe_fetch",
            lambda url, **_kw: SsrfResponse(
                200, {"Content-Type": "application/pdf"}, b"", url
            ),
        )
        validate_file_url("https://arxiv.org/pdf/2301.00001", "document")

    def test_rejects_html_content_type_on_document_url(self, monkeypatch):
        monkeypatch.setattr(
            "model_hub.views.utils.utils.safe_fetch",
            lambda url, **_kw: SsrfResponse(
                200, {"Content-Type": "text/html; charset=utf-8"}, b"", url
            ),
        )
        with pytest.raises(ValueError, match="document"):
            validate_file_url("https://example.com/login.pdf", "document")

    def test_rejects_unsupported_odt_extension(self, monkeypatch):
        monkeypatch.setattr(
            "model_hub.views.utils.utils.safe_fetch",
            lambda url, **_kw: SsrfResponse(200, {}, b"", url),
        )
        with pytest.raises(ValueError):
            validate_file_url("https://example.com/doc.odt", "document")


class TestDetermineDataTypeAndMediaUrls:
    def test_sparse_columns_preserve_inferred_types(self, monkeypatch):
        monkeypatch.setattr(
            "model_hub.models.choices.is_document_url",
            lambda url: url.endswith(".pdf"),
        )
        assert (
            determine_data_type(pd.Series(["10", None, "20"]))
            == DataTypeChoices.INTEGER.value
        )
        assert (
            determine_data_type(pd.Series(["1.5", float("nan"), "2.5"]))
            == DataTypeChoices.FLOAT.value
        )
        assert (
            determine_data_type(pd.Series(["true", None, "false"]))
            == DataTypeChoices.BOOLEAN.value
        )
        assert (
            determine_data_type(
                pd.Series(
                    ["https://example.com/a.pdf", None, "https://example.com/b.pdf"]
                )
            )
            == DataTypeChoices.DOCUMENT.value
        )

    def test_presigned_query_urls_detected_as_image_and_audio(self):
        assert is_image_url(
            "https://bucket.s3.amazonaws.com/pic.png?X-Amz-Signature=abc"
        )
        assert is_audio_url(
            "https://bucket.s3.amazonaws.com/clip.m4a?X-Amz-Signature=abc"
        )
        assert is_audio_url("https://bucket.s3.amazonaws.com/clip.flac?sig=1")

    def test_is_document_url_rejects_html_and_json_and_accepts_charset_txt(
        self, monkeypatch
    ):
        monkeypatch.setattr(
            "model_hub.models.choices.safe_fetch",
            lambda url, **_kw: SsrfResponse(
                200, {"Content-Type": "text/html; charset=utf-8"}, b"", url
            ),
        )
        assert is_document_url("https://example.com/about") is False

        monkeypatch.setattr(
            "model_hub.models.choices.safe_fetch",
            lambda url, **_kw: SsrfResponse(
                200, {"Content-Type": "application/json"}, b"", url
            ),
        )
        assert is_document_url("https://api.example.com/items") is False

        # Small text/plain with charset parameter must be accepted
        monkeypatch.setattr(
            "model_hub.models.choices.safe_fetch",
            lambda url, **_kw: SsrfResponse(
                200,
                {"Content-Type": "text/plain; charset=utf-8", "Content-Length": "12"},
                b"",
                url,
            ),
        )
        assert is_document_url("https://example.com/note") is True

    def test_jsonl_python_list_of_image_urls_detected_as_images(self):
        col = pd.Series(
            [
                ["https://example.com/1.png", "https://example.com/2.jpg"],
                ["https://example.com/3.webp", "https://example.com/4.png"],
            ]
        )
        assert determine_data_type(col) == DataTypeChoices.IMAGES.value


class TestUpdateCellValueHelpersAndBehavior:
    def test_extract_document_name_never_returns_base64(self):
        assert _extract_document_name(_pdf_data_uri("report.pdf")) == "report.pdf"
        assert _extract_document_name(_pdf_data_uri()) == ""
        assert (
            _extract_document_name("https://cdn.example.com/docs/my%20file.pdf?sig=1")
            == "my file.pdf"
        )
        uploaded = SimpleUploadedFile(
            "contract.docx", b"PK\x03\x04", content_type="application/octet-stream"
        )
        assert _extract_document_name(uploaded, uploaded) == "contract.docx"

    def test_numeric_and_boolean_parsers(self):
        assert _parse_exact_integer_value("9007199254740993") == "9007199254740993"
        assert _parse_exact_integer_value(0) == "0"
        with pytest.raises((ValueError, OverflowError)):
            _parse_exact_integer_value("1e100000")
        with pytest.raises(ValueError):
            _parse_exact_integer_value(False)

        assert _parse_finite_float_value(0.0) == 0.0
        with pytest.raises(ValueError):
            _parse_finite_float_value("nan")
        with pytest.raises(ValueError):
            _parse_finite_float_value("inf")

        assert _parse_boolean_value(False) == "false"
        assert _parse_boolean_value(True) == "true"
        assert _parse_boolean_value("tRuE") == "true"
        assert _parse_boolean_value("fAlSe") == "false"
        assert _parse_boolean_value("PASSED") == "true"
        assert _parse_boolean_value("maybe") is None

    def _run_update(
        self,
        data_type,
        new_value,
        *,
        existing_value="https://storage.test/old.pdf",
        files=None,
    ):
        dataset_id = uuid.uuid4()
        org_id = uuid.uuid4()
        row_id = uuid.uuid4()
        col_id = uuid.uuid4()

        cell = MagicMock()
        cell.dataset = SimpleNamespace(organization_id=org_id)
        cell.dataset_id = dataset_id
        cell.value = existing_value
        cell.value_infos = json.dumps({"document_name": "old.pdf"})
        cell.status = CellStatus.PASS.value
        cell.column_metadata = {}
        cell.column = SimpleNamespace(
            id=col_id,
            name="col",
            data_type=data_type,
            source="OTHERS",
            source_id=None,
        )

        req = SimpleNamespace(
            validated_data={
                "row_id": row_id,
                "column_id": col_id,
                "new_value": new_value,
            },
            data={"new_value": new_value},
            FILES=files or {},
            organization=SimpleNamespace(id=org_id),
        )
        qs = MagicMock()
        qs.filter.return_value.values_list.return_value.first.return_value = (
            dataset_id,
            org_id,
        )
        cell_qs = MagicMock()
        cell_qs.filter.return_value.order_by.return_value.__getitem__.return_value = [
            cell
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
                "model_hub.views.develop_dataset.cell_edit_refusal",
                return_value=None,
            ),
            patch("model_hub.views.develop_dataset.mark_dataset_updated"),
        ):
            response = inspect.unwrap(view.post)(view, req, str(dataset_id))
        return response, cell

    def test_falsy_primitives_and_json_arrays_are_preserved(self):
        resp, cell = self._run_update(
            DataTypeChoices.INTEGER.value, 0, existing_value="5"
        )
        assert resp.status_code == status.HTTP_200_OK
        assert cell.value == "0"

        resp, cell = self._run_update(
            DataTypeChoices.FLOAT.value, 0.0, existing_value="1.5"
        )
        assert resp.status_code == status.HTTP_200_OK
        assert cell.value == 0.0

        resp, cell = self._run_update(
            DataTypeChoices.BOOLEAN.value, False, existing_value="true"
        )
        assert resp.status_code == status.HTTP_200_OK
        assert cell.value == "false"

        resp, cell = self._run_update(
            DataTypeChoices.JSON.value, [1, 2], existing_value="{}"
        )
        assert resp.status_code == status.HTTP_200_OK
        assert cell.value == "[1, 2]"

        resp, cell = self._run_update(
            DataTypeChoices.JSON.value, '["a", "b"]', existing_value="{}"
        )
        assert resp.status_code == status.HTTP_200_OK
        assert cell.value == '["a", "b"]'

        resp, cell = self._run_update(
            DataTypeChoices.JSON.value, {}, existing_value='{"x": 1}'
        )
        assert resp.status_code == status.HTTP_200_OK
        assert cell.value == "{}"

        resp, cell = self._run_update(
            DataTypeChoices.ARRAY.value, [], existing_value="[1]"
        )
        assert resp.status_code == status.HTTP_200_OK
        assert cell.value == "[]"

    def test_media_upload_failure_does_not_wipe_existing_cell(self):
        with patch(
            "model_hub.views.develop_dataset.upload_document_to_s3",
            side_effect=ValueError("bad doc"),
        ):
            resp, cell = self._run_update(
                DataTypeChoices.DOCUMENT.value,
                "https://bad.example/file.pdf",
                existing_value="https://storage.test/keep.pdf",
            )
        assert resp.status_code == status.HTTP_400_BAD_REQUEST
        assert cell.value == "https://storage.test/keep.pdf"
        assert cell.status == CellStatus.PASS.value
        cell.save.assert_not_called()

        with patch(
            "model_hub.views.develop_dataset.upload_image_to_s3",
            side_effect=ValueError("bad img"),
        ):
            resp, cell = self._run_update(
                DataTypeChoices.IMAGE.value,
                "https://bad.example/pic.png",
                existing_value="https://storage.test/keep.png",
            )
        assert resp.status_code == status.HTTP_400_BAD_REQUEST
        assert cell.value == "https://storage.test/keep.png"
        cell.save.assert_not_called()

    def test_audio_error_never_exposes_pip_install_instructions(self):
        with patch(
            "model_hub.views.develop_dataset.upload_audio_to_s3_duration",
            side_effect=ValueError(
                "`soundfile` is part of the optional `audio` dependency group; "
                "run `pip install '.[audio]'`"
            ),
        ):
            resp, cell = self._run_update(
                DataTypeChoices.AUDIO.value,
                "data:audio/wav;base64,UklGRg==",
                existing_value="https://storage.test/keep.wav",
            )
        assert resp.status_code == status.HTTP_400_BAD_REQUEST
        body = str(resp.data)
        assert "pip install" not in body
        assert "dependency group" not in body
        assert cell.value == "https://storage.test/keep.wav"
        cell.save.assert_not_called()

    def test_document_invalid_text_returns_400_instead_of_200_wipe(self):
        resp, cell = self._run_update(
            DataTypeChoices.DOCUMENT.value,
            "not-a-valid-document-url",
            existing_value="https://storage.test/keep.pdf",
        )
        assert resp.status_code == status.HTTP_400_BAD_REQUEST
        assert cell.value == "https://storage.test/keep.pdf"
        cell.save.assert_not_called()

    def test_document_multipart_upload_preserves_filename(self):
        uploaded = SimpleUploadedFile(
            "quarterly.pdf", b"%PDF-1.4\n%%EOF\n", content_type="application/pdf"
        )
        with patch(
            "model_hub.views.develop_dataset.upload_document_to_s3",
            return_value="https://storage.test/documents/ds/abc.pdf",
        ) as mock_upload:
            resp, cell = self._run_update(
                DataTypeChoices.DOCUMENT.value,
                uploaded,
                files={"new_value": uploaded},
            )
        assert resp.status_code == status.HTTP_200_OK
        assert mock_upload.call_args.kwargs["bucket_name"] == UPLOAD_BUCKET_NAME
        assert json.loads(cell.value_infos)["document_name"] == "quarterly.pdf"

    def test_sparse_cell_materialized_when_row_and_column_exist(self):
        dataset_id = uuid.uuid4()
        org_id = uuid.uuid4()
        row_id = uuid.uuid4()
        col_id = uuid.uuid4()
        fake_row = SimpleNamespace(id=row_id, dataset_id=dataset_id, deleted=False)
        fake_col = SimpleNamespace(
            id=col_id,
            name="notes",
            dataset_id=dataset_id,
            data_type=DataTypeChoices.TEXT.value,
            source="OTHERS",
            source_id=None,
            deleted=False,
        )
        created_cell = MagicMock()
        created_cell.column = fake_col

        req = SimpleNamespace(
            validated_data={
                "row_id": row_id,
                "column_id": col_id,
                "new_value": "hello sparse",
            },
            data={"new_value": "hello sparse"},
            FILES={},
            organization=SimpleNamespace(id=org_id),
        )
        qs = MagicMock()
        qs.filter.return_value.values_list.return_value.first.return_value = (
            dataset_id,
            org_id,
        )
        empty_matches = MagicMock()
        empty_matches.filter.return_value.order_by.return_value.__getitem__.return_value = []
        no_conflict = MagicMock()
        no_conflict.exists.return_value = False

        mock_cell_cls = MagicMock(return_value=created_cell)
        mock_cell_cls.objects.select_related.return_value = empty_matches
        mock_cell_cls.objects.filter.return_value = no_conflict

        view = UpdateCellValueView()
        with (
            patch(
                "model_hub.views.develop_dataset._request_dataset_queryset",
                return_value=qs,
            ),
            patch(
                "model_hub.views.develop_dataset.Row.objects.filter",
                return_value=MagicMock(first=MagicMock(return_value=fake_row)),
            ),
            patch(
                "model_hub.views.develop_dataset.Column.objects.filter",
                return_value=MagicMock(first=MagicMock(return_value=fake_col)),
            ),
            patch(
                "model_hub.views.develop_dataset.Cell",
                mock_cell_cls,
            ),
            patch(
                "model_hub.views.develop_dataset.cell_edit_refusal",
                return_value=None,
            ),
            patch("model_hub.views.develop_dataset.mark_dataset_updated"),
        ):
            resp = inspect.unwrap(view.post)(view, req, str(dataset_id))

        assert resp.status_code == status.HTTP_200_OK
        mock_cell_cls.assert_called_once()
        assert created_cell.value == "hello sparse"
        created_cell.save.assert_called_once()


class TestColumnTypeValidationAndConversionMedia:
    def test_preview_validation_for_document_and_audio(self):
        view = UpdateColumnTypeView()
        cells = [
            SimpleNamespace(value="not-a-url"),
            SimpleNamespace(value="https://example.com/report.pdf"),
            SimpleNamespace(value=_pdf_data_uri("r.pdf")),
            SimpleNamespace(value=""),
            SimpleNamespace(value="{}"),
        ]
        doc_res = view._get_validation_result(cells, DataTypeChoices.DOCUMENT.value)
        assert doc_res["invalid_count"] == 1
        assert doc_res["invalid_values"] == ["not-a-url"]

        audio_cells = [
            SimpleNamespace(value="plain text"),
            SimpleNamespace(value="https://example.com/a.mp3"),
            SimpleNamespace(value="data:audio/mpeg;base64,SUQz"),
            SimpleNamespace(value=None),
        ]
        audio_res = view._get_validation_result(
            audio_cells, DataTypeChoices.AUDIO.value
        )
        assert audio_res["invalid_count"] == 1
        assert audio_res["invalid_values"] == ["plain text"]

    def test_convert_document_and_audio_bypass_validate_for_own_storage(
        self, monkeypatch
    ):
        monkeypatch.setattr(
            "model_hub.views.develop_dataset.UPLOAD_BUCKET_NAME", "custom-bucket"
        )
        own_doc = "https://custom-bucket.s3.amazonaws.com/documents/ds/abc"
        own_audio = "https://custom-bucket.s3.amazonaws.com/audio/ds/abc.mp3"

        doc_conv = DatatypeConverter(DataTypeChoices.DOCUMENT.value, dataset_id="ds")
        doc_cell = SimpleNamespace(
            value=own_doc,
            value_infos=json.dumps({"document_name": "spec.pdf"}),
            dataset=SimpleNamespace(organization_id="org-1"),
        )
        with patch("model_hub.views.develop_dataset.validate_file_url") as mock_val:
            val, infos = doc_conv._convert_cell_to_document(doc_cell)
        mock_val.assert_not_called()
        assert val == own_doc
        assert infos["document_name"] == "spec.pdf"

        audio_conv = DatatypeConverter(DataTypeChoices.AUDIO.value, dataset_id="ds")
        audio_cell = SimpleNamespace(
            id="c1",
            value=own_audio,
            column_metadata={},
            dataset=SimpleNamespace(organization_id="org-1"),
        )
        with (
            patch("model_hub.views.develop_dataset.validate_file_url") as mock_val,
            patch(
                "model_hub.views.develop_dataset.upload_audio_to_s3_duration",
                return_value=(own_audio, 4.25),
            ),
        ):
            val, infos = audio_conv._convert_cell_to_audio(audio_cell)
        mock_val.assert_not_called()
        assert val == own_audio
        assert infos == {}
        assert audio_cell.column_metadata["audio_duration_seconds"] == 4.25

        # Default empty "{}" on audio converts to None
        empty_audio_cell = SimpleNamespace(value="{}", column_metadata={})
        assert audio_conv._convert_cell_to_audio(empty_audio_cell) == (None, {})

    def test_add_rows_from_file_media_resolver_supports_document_and_images(self):
        resolver = AddRowsFromFile._media_resolver("ds-1")
        doc_col = SimpleNamespace(name="doc", data_type=DataTypeChoices.DOCUMENT.value)
        imgs_col = SimpleNamespace(name="pics", data_type=DataTypeChoices.IMAGES.value)

        with (
            patch("model_hub.views.develop_dataset.validate_file_url"),
            patch(
                "model_hub.views.develop_dataset.upload_document_to_s3",
                return_value="https://storage.test/documents/ds-1/x.pdf",
            ),
            patch(
                "model_hub.views.develop_dataset.upload_image_to_s3",
                side_effect=[
                    "https://storage.test/images/ds-1/1.png",
                    "https://storage.test/images/ds-1/2.png",
                ],
            ),
        ):
            doc_val = resolver(0, doc_col, "https://example.com/guide.pdf")
            doc_infos = json.loads(resolver.value_infos(0, doc_col))
            imgs_val = resolver(
                0,
                imgs_col,
                "https://example.com/1.png, https://example.com/2.png",
            )

        assert doc_val == "https://storage.test/documents/ds-1/x.pdf"
        assert doc_infos == {
            "document_url": "https://storage.test/documents/ds-1/x.pdf",
            "document_name": "guide.pdf",
        }
        assert json.loads(imgs_val) == [
            "https://storage.test/images/ds-1/1.png",
            "https://storage.test/images/ds-1/2.png",
        ]

    def test_add_data_rows_prepare_supports_images_and_clean_document_name(self):
        dataset = SimpleNamespace(organization_id="org-1")
        doc_col = SimpleNamespace(name="doc", data_type=DataTypeChoices.DOCUMENT.value)
        imgs_col = SimpleNamespace(name="imgs", data_type=DataTypeChoices.IMAGES.value)
        row_data = {
            "cells": [
                {"column_name": "doc", "value": _pdf_data_uri("invoice.pdf")},
                {
                    "column_name": "imgs",
                    "value": '["https://example.com/a.png", "https://example.com/b.png"]',
                },
            ]
        }
        with (
            patch(
                "model_hub.views.develop_dataset.upload_document_to_s3",
                return_value="https://storage.test/documents/ds/inv.pdf",
            ),
            patch(
                "model_hub.views.develop_dataset.upload_image_to_s3",
                side_effect=[
                    "https://storage.test/images/ds/a.png",
                    "https://storage.test/images/ds/b.png",
                ],
            ),
        ):
            prepared = AddDataRowsView._prepare_row_cells(
                dataset, "ds", [doc_col, imgs_col], row_data
            )

        assert prepared[0][1] == "https://storage.test/documents/ds/inv.pdf"
        assert json.loads(prepared[0][2]) == {
            "document_url": "https://storage.test/documents/ds/inv.pdf",
            "document_name": "invoice.pdf",
        }
        assert json.loads(prepared[1][1]) == [
            "https://storage.test/images/ds/a.png",
            "https://storage.test/images/ds/b.png",
        ]
