"""Tests for AddRowsFromFile document link resolution and fallback behavior."""

import json
from types import SimpleNamespace
from unittest.mock import patch

from model_hub.models.choices import DataTypeChoices
from model_hub.views.develop_dataset import AddRowsFromFile


def _doc_column(name: str = "doc") -> SimpleNamespace:
    return SimpleNamespace(name=name, data_type=DataTypeChoices.DOCUMENT.value)


class TestAddRowsFromFileDocumentFallback:
    def test_404_document_link_preserves_original_url_on_validation_or_upload_failure(
        self,
    ) -> None:
        resolver = AddRowsFromFile._media_resolver("ds-1")
        col = _doc_column()
        missing_validate_url = "https://example.com/missing-head.pdf"
        missing_upload_url = "https://example.com/missing-get.pdf"

        with (
            patch(
                "model_hub.views.develop_dataset.validate_file_url",
                side_effect=ValueError("Document URL returned HTTP 404"),
            ),
            patch(
                "model_hub.views.develop_dataset.upload_document_to_s3"
            ) as mock_upload,
        ):
            resolved_head = resolver(0, col, missing_validate_url)

        assert resolved_head == missing_validate_url
        assert resolved_head != "None"
        assert resolver.value_infos(0, col) is None
        mock_upload.assert_not_called()

        with (
            patch("model_hub.views.develop_dataset.validate_file_url"),
            patch(
                "model_hub.views.develop_dataset.upload_document_to_s3",
                side_effect=ValueError("Failed to download document: HTTP 404"),
            ),
        ):
            resolved_get = resolver(1, col, f"  {missing_upload_url}  ")

        assert resolved_get == missing_upload_url
        assert resolved_get != "None"
        assert resolver.value_infos(1, col) is None

    def test_html_webpage_link_preserves_original_url(self) -> None:
        resolver = AddRowsFromFile._media_resolver("ds-1")
        col = _doc_column()
        page_url = "https://example.com/docs/overview"

        with (
            patch(
                "model_hub.views.develop_dataset.validate_file_url",
                side_effect=ValueError("URL does not point to a supported document"),
            ),
            patch(
                "model_hub.views.develop_dataset.upload_document_to_s3"
            ) as mock_upload,
        ):
            resolved = resolver(0, col, page_url)

        assert resolved == page_url
        assert resolved != "None"
        assert resolver.value_infos(0, col) is None
        mock_upload.assert_not_called()

    def test_working_pdf_link_uploads_and_populates_value_infos(self) -> None:
        resolver = AddRowsFromFile._media_resolver("ds-1")
        col = _doc_column()
        source_url = "https://example.com/files/report.pdf"
        stored_url = "https://storage.test/documents/ds-1/uploaded.pdf"

        with (
            patch("model_hub.views.develop_dataset.validate_file_url") as mock_validate,
            patch(
                "model_hub.views.develop_dataset.upload_document_to_s3",
                return_value=stored_url,
            ) as mock_upload,
        ):
            resolved = resolver(0, col, source_url)

        mock_validate.assert_called_once_with(source_url, "document")
        mock_upload.assert_called_once()
        assert resolved == stored_url
        raw_infos = resolver.value_infos(0, col)
        assert raw_infos is not None
        assert json.loads(raw_infos) == {
            "document_url": stored_url,
            "document_name": "report.pdf",
        }

    def test_empty_and_whitespace_document_cells_return_empty_string_without_network(
        self,
    ) -> None:
        resolver = AddRowsFromFile._media_resolver("ds-1")
        col = _doc_column()

        with (
            patch("model_hub.views.develop_dataset.validate_file_url") as mock_validate,
            patch(
                "model_hub.views.develop_dataset.upload_document_to_s3"
            ) as mock_upload,
        ):
            for idx, empty_value in enumerate((None, float("nan"), "", "   ")):
                resolved = resolver(idx, col, empty_value)
                assert resolved == ""
                assert resolved != "None"
                assert resolver.value_infos(idx, col) is None

        mock_validate.assert_not_called()
        mock_upload.assert_not_called()

    def test_fallback_result_is_cached_by_row_column_and_type(self) -> None:
        resolver = AddRowsFromFile._media_resolver("ds-1")
        col = _doc_column()
        broken_url = "https://example.com/private/expired.pdf"

        with (
            patch("model_hub.views.develop_dataset.validate_file_url") as mock_validate,
            patch(
                "model_hub.views.develop_dataset.upload_document_to_s3",
                side_effect=ValueError("HTTP 403 Forbidden"),
            ) as mock_upload,
        ):
            first = resolver(0, col, broken_url)
            second = resolver(0, col, broken_url)

        assert first == broken_url
        assert second == broken_url
        assert resolver.value_infos(0, col) is None
        mock_validate.assert_called_once_with(broken_url, "document")
        mock_upload.assert_called_once()
