"""Unit tests for Datasets backend security hardening (DS-SEC-01..05)."""

from __future__ import annotations

import io
import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pandas as pd
from django.core.files.uploadedfile import SimpleUploadedFile
from rest_framework.test import APIRequestFactory, force_authenticate

from model_hub.services import file_import_limits
from model_hub.utils.file_reader import FileProcessor
from model_hub.views import develop_dataset as dd_views
from model_hub.views.datasets.create import file_upload as file_upload_views
from model_hub.views.datasets.create.huggingface import CreateDatasetFromHuggingFaceView


def _authed_request(method: str, path: str, data=None, format: str = "json"):
    factory = APIRequestFactory()
    fn = getattr(factory, method)
    req = fn(path, data=data, format=format)
    org = SimpleNamespace(id=uuid.uuid4(), name="OrgA")
    ws = SimpleNamespace(id=uuid.uuid4(), organization=org)
    user = SimpleNamespace(
        id=uuid.uuid4(),
        is_authenticated=True,
        organization=org,
        workspace=ws,
    )
    force_authenticate(req, user=user)
    req.user = user
    req.organization = org
    req.workspace = ws
    return req


class TestCsvFormulaEscaping:
    """DS-SEC-01: CSV formula injection escaping on cells and headers."""

    def test_sanitize_csv_cell_prefixes_all_formula_triggers(self):
        for prefix in ("=", "+", "-", "@", "\t", "\r"):
            raw = f"{prefix}CMD|' /C calc'!A0"
            assert dd_views.sanitize_csv_cell(raw) == "'" + raw

        assert dd_views.sanitize_csv_cell("normal text") == "normal text"
        assert dd_views.sanitize_csv_cell("1 + 1") == "1 + 1"
        assert dd_views.sanitize_csv_cell("") == ""
        assert dd_views.sanitize_csv_cell(42) == 42
        assert dd_views.sanitize_csv_cell(None) is None

    def test_download_dataset_view_escapes_headers_and_cells(self):
        dataset = SimpleNamespace(
            id=uuid.uuid4(),
            name="formula_ds",
            column_order=[],
            dataset_config={},
            source="others",
        )
        col1 = SimpleNamespace(id=uuid.uuid4(), name="=HYPERLINK(\"http://evil\")")
        col2 = SimpleNamespace(id=uuid.uuid4(), name="output")
        row1 = SimpleNamespace(id=uuid.uuid4(), order=0)

        cell1 = SimpleNamespace(row_id=row1.id, column_id=col1.id, value="=1+1")
        cell2 = SimpleNamespace(row_id=row1.id, column_id=col2.id, value="@SUM(A1:A2)")

        ds_qs = MagicMock()
        ds_qs.filter.return_value.first.return_value = dataset

        cols_ordered = MagicMock()
        cols_ordered.exclude.return_value = [col1, col2]
        cols_ordered.__iter__.return_value = iter([col1, col2])
        cols_qs = MagicMock()
        cols_qs.order_by.return_value = cols_ordered

        rows_qs = MagicMock()
        rows_qs.count.return_value = 1
        rows_qs.__iter__.return_value = iter([row1])
        rows_filter = MagicMock()
        rows_filter.order_by.return_value = rows_qs

        cells_qs = MagicMock()
        cells_qs.select_related.return_value = [cell1, cell2]

        req = _authed_request("get", f"/model-hub/develop-dataset/{dataset.id}/download/")
        with (
            patch(
                "model_hub.services.dataset_permissions.enforce_dataset_operation",
                return_value=None,
            ),
            patch.object(dd_views, "_request_dataset_queryset", return_value=ds_qs),
            patch.object(dd_views.Column.objects, "filter", return_value=cols_qs),
            patch.object(dd_views.Row.objects, "filter", return_value=rows_filter),
            patch.object(dd_views.Cell.objects, "filter", return_value=cells_qs),
        ):
            resp = dd_views.DownloadDatasetView.as_view()(req, dataset_id=dataset.id)

        assert resp.status_code == 200
        body = b"".join(resp.streaming_content).decode("utf-8")
        lines = body.strip().splitlines()
        assert lines[0].startswith('"\'=HYPERLINK(') or lines[0].startswith("'=HYPERLINK(")
        assert "'=1+1" in lines[1]
        assert "'@SUM(A1:A2)" in lines[1]


class TestImportShapeAndReaderCaps:
    """DS-SEC-02: Enforce shape cap in AddRowsFromFile and row caps in FileProcessor."""

    def test_file_processor_rejects_oversized_csv_before_full_materialization(
        self, monkeypatch
    ):
        monkeypatch.setattr(
            "model_hub.utils.file_reader.MAX_IMPORT_ROWS", 3
        )
        csv_bytes = b"col1\n1\n2\n3\n4\n"
        f = SimpleUploadedFile("big.csv", csv_bytes, content_type="text/csv")
        df, err = FileProcessor.process_file(f)
        assert df is None
        assert err is not None
        assert "exceeds" in err.lower()

    def test_file_processor_rejects_oversized_jsonl(self, monkeypatch):
        monkeypatch.setattr(
            "model_hub.utils.file_reader.MAX_IMPORT_ROWS", 2
        )
        jsonl_bytes = b'{"a":1}\n{"a":2}\n{"a":3}\n'
        f = SimpleUploadedFile("big.jsonl", jsonl_bytes, content_type="application/json")
        df, err = FileProcessor.process_file(f)
        assert df is None
        assert err is not None
        assert "exceeds" in err.lower()

    def test_add_rows_from_file_enforces_check_import_shape(self, monkeypatch):
        dataset_id = uuid.uuid4()
        dataset = SimpleNamespace(id=dataset_id, organization=SimpleNamespace(id=uuid.uuid4()))
        ds_qs = MagicMock()
        ds_qs.filter.return_value.first.return_value = dataset

        # 5 rows x 3 cols = 15 cells, cap cells at 10
        monkeypatch.setattr(file_import_limits, "MAX_IMPORT_CELLS", 10)
        wide_df = pd.DataFrame({"a": [1, 2, 3, 4, 5], "b": [1, 2, 3, 4, 5], "c": [1, 2, 3, 4, 5]})

        upload = SimpleUploadedFile("rows.csv", b"a,b,c\n1,2,3\n", content_type="text/csv")
        req = _authed_request(
            "post",
            f"/model-hub/develop-dataset/{dataset_id}/add-rows-file/",
            data={"dataset_id": str(dataset_id), "file": upload},
            format="multipart",
        )
        with (
            patch(
                "model_hub.services.dataset_permissions.enforce_dataset_operation",
                return_value=None,
            ),
            patch.object(dd_views, "_request_dataset_queryset", return_value=ds_qs),
            patch.object(
                dd_views.FileProcessor, "process_file", return_value=(wide_df, None)
            ),
        ):
            resp = dd_views.AddRowsFromFile.as_view()(req, dataset_id=dataset_id)

        assert resp.status_code == 400
        assert "exceeds" in str(resp.data).lower()


class TestLegacyViewsTenantScoping:
    """DS-SEC-03: Legacy views in develop_dataset.py must enforce tenant scoping."""

    def test_legacy_add_api_column_view_returns_404_when_unscoped(self):
        ds_qs = MagicMock()
        ds_qs.filter.return_value.first.return_value = None
        req = _authed_request(
            "post",
            f"/model-hub/legacy/{uuid.uuid4()}/",
            data={
                "column_name": "api_col",
                "config": {"url": "https://example.com", "method": "GET", "output_type": "text"},
            },
        )
        with (
            patch.object(dd_views, "_request_dataset_queryset", return_value=ds_qs),
            patch.object(dd_views.Column.objects, "create") as mock_create,
        ):
            resp = dd_views.AddApiColumnView.as_view()(req, dataset_id=uuid.uuid4())
        assert resp.status_code == 404
        mock_create.assert_not_called()

    def test_legacy_execute_python_code_view_returns_404_when_unscoped(self):
        ds_qs = MagicMock()
        ds_qs.filter.return_value.first.return_value = None
        req = _authed_request(
            "post",
            f"/model-hub/legacy/{uuid.uuid4()}/",
            data={"code": "def main(): return 1", "new_column_name": "py_col"},
        )
        with (
            patch.object(dd_views, "_request_dataset_queryset", return_value=ds_qs),
            patch.object(dd_views.Column.objects, "create") as mock_create,
        ):
            resp = dd_views.ExecutePythonCodeView.as_view()(req, dataset_id=uuid.uuid4())
        assert resp.status_code == 404
        mock_create.assert_not_called()

    def test_legacy_conditional_column_view_returns_404_when_unscoped(self):
        ds_qs = MagicMock()
        ds_qs.filter.return_value.first.return_value = None
        req = _authed_request(
            "post",
            f"/model-hub/legacy/{uuid.uuid4()}/",
            data={"config": [{"branch_type": "else"}], "new_column_name": "cond_col"},
        )
        with (
            patch.object(dd_views, "_request_dataset_queryset", return_value=ds_qs),
            patch.object(dd_views.Column.objects, "create") as mock_create,
        ):
            resp = dd_views.ConditionalColumnView.as_view()(req, dataset_id=uuid.uuid4())
        assert resp.status_code == 404
        mock_create.assert_not_called()


class TestHuggingFaceSecurity:
    """DS-SEC-04: Query parameter encoding & row/column caps in HF import."""

    def test_get_huggingface_dataset_info_uses_params_not_string_interpolation(self):
        view = CreateDatasetFromHuggingFaceView()
        fake_resp = MagicMock()
        fake_resp.json.return_value = {
            "size": {"splits": [{"split": "train", "num_rows": 10}]}
        }
        injected_name = "org/ds&extra=1#frag"
        with patch(
            "model_hub.views.datasets.create.huggingface.requests.get",
            return_value=fake_resp,
        ) as mock_get:
            info = view.get_huggingface_dataset_info(injected_name, "train")

        assert info == {"split": "train", "num_rows": 10}
        mock_get.assert_called_once()
        args, kwargs = mock_get.call_args
        assert args[0] == "https://datasets-server.huggingface.co/size"
        assert kwargs["params"] == {"dataset": injected_name}

    def test_hf_create_rejects_num_rows_over_max_import_rows(self):
        req = _authed_request(
            "post",
            "/model-hub/datasets/huggingface/",
            data={
                "name": "hf-ds",
                "model_type": "GenerativeLLM",
                "num_rows": file_import_limits.MAX_IMPORT_ROWS + 1,
                "huggingface_dataset_name": "squad",
                "huggingface_dataset_config": "plain_text",
                "huggingface_dataset_split": "train",
            },
        )
        with (
            patch(
                "model_hub.services.dataset_permissions.enforce_dataset_operation",
                return_value=None,
            ),
            patch(
                "model_hub.views.datasets.create.huggingface.huggingface_import_available",
                return_value=True,
            ),
            patch(
                "model_hub.validators.dataset_validators.validate_dataset_name_unique",
                return_value=None,
            ),
        ):
            resp = CreateDatasetFromHuggingFaceView.as_view()(req)

        assert resp.status_code == 400
        assert "maximum" in str(resp.data).lower()


class TestSanitizedErrorResponses:
    """DS-SEC-05: Raw str(e) must not leak internal details to clients."""

    def test_upload_cell_media_sanitizes_internal_exception_in_value_infos(self):
        secret_err = RuntimeError("s3://internal-prod-bucket/secret-key access denied")
        cell_data = {
            "cell_id": uuid.uuid4(),
            "cell_value": "https://example.com/pic.png",
            "value_infos": "{}",
            "data_type": "image",
            "cell_updated_at": None,
        }
        with patch.object(
            file_upload_views, "upload_image_to_s3", side_effect=secret_err
        ):
            result = file_upload_views.upload_cell_media(cell_data, uuid.uuid4())

        assert result["success"] is False
        assert "internal-prod-bucket" not in str(result["value_infos"])
        assert result["value_infos"]["reason"] == "Media upload failed."
