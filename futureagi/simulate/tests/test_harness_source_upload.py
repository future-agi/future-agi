import hashlib
import io
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4
from zipfile import ZipFile

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from rest_framework.test import APIRequestFactory, force_authenticate

from model_hub.services.kb_snapshot import CapturedKnowledgeBaseSource
from model_hub.utils import spreadsheet_reader
from simulate.services import harness_source_reviews, harness_sources
from simulate.services.harness_versioning import read as version_reads
from simulate.services.hosted_harness import HostedHarnessError
from simulate.views.harness_environment import HarnessEnvironmentViewSet


@pytest.fixture(autouse=True)
def _world_snapshot_present(monkeypatch):
    """These stand-in environments have no world snapshot; the refusal has its own test."""
    monkeypatch.setattr(
        "simulate.services.harness_sources.world_snapshot_missing", lambda env: False
    )


def test_prepare_upload_accepts_repeated_multipart_files(monkeypatch):
    environment = SimpleNamespace(id=uuid4())
    version_id = uuid4()
    monkeypatch.setattr(version_reads, "require_versioning", lambda: None)
    monkeypatch.setattr(HarnessEnvironmentViewSet, "_job", lambda *_: environment)

    def prepare(job, uploads, **kwargs):
        assert job is environment
        assert [(upload.name, upload.read()) for upload in uploads] == [
            ("first.txt", b"reference"),
            ("second.csv", b"id\n42"),
        ]
        assert kwargs["expected_environment_version_id"] == version_id
        assert kwargs["target_table"] == "customers"
        assert kwargs["expected_draft"] == {"id": None, "revision": 0}
        return {"import_ref": "test-review"}

    monkeypatch.setattr(harness_sources, "prepare_upload_import", prepare)
    url = (
        f"/simulate/api/harness-environments/{environment.id}/sources/uploads/prepare/"
    )
    request = APIRequestFactory().post(
        url,
        {
            "expected_environment_version_id": str(version_id),
            "target_table": "customers",
            "expected_draft_revision": "0",
            "files": [
                SimpleUploadedFile("first.txt", b"reference"),
                SimpleUploadedFile("second.csv", b"id\n42"),
            ],
        },
        format="multipart",
    )
    force_authenticate(request, user=SimpleNamespace(is_authenticated=True))
    action = HarnessEnvironmentViewSet.prepare_source_upload
    view = HarnessEnvironmentViewSet.as_view(
        {"post": "prepare_source_upload"}, **action.kwargs
    )
    response = view(request, pk=environment.id)
    assert response.status_code == 200
    assert response.data["import_ref"] == "test-review"


def _capture(monkeypatch, name, content, purpose=None):
    monkeypatch.setattr(
        harness_sources,
        "_require_import_basis",
        lambda *args: harness_sources.drafts.NO_DRAFT,
    )
    monkeypatch.setattr(
        harness_sources,
        "_prepare_captured",
        lambda environment, captured, current_ref, target_table: captured,
    )
    uploaded = io.BytesIO(content)
    uploaded.name = name
    return harness_sources.prepare_upload_import(
        SimpleNamespace(),
        uploaded,
        purpose=purpose,
        expected_environment_version_id="version",
        expected_draft={"id": None, "revision": 0},
    )


@pytest.mark.parametrize(
    ("name", "purpose", "role", "media_type"),
    [
        ("guide.pdf", "policy", "policy", "application/pdf"),
        ("notes.txt", None, "reference", "text/plain"),
        ("records.csv", None, "seed_records", "text/csv"),
        ("records.json", None, "seed_records", "application/json"),
    ],
)
def test_upload_purpose_and_media_type(monkeypatch, name, purpose, role, media_type):
    source = _capture(monkeypatch, name, b"content", purpose)[0]
    assert (source.role, source.media_type) == (role, media_type)
    assert source.origin["kind"] == "upload"
    assert "uploaded_url" not in source.origin


def test_upload_rejects_unsupported_purpose(monkeypatch):
    with pytest.raises(HostedHarnessError) as caught:
        _capture(monkeypatch, "records.csv", b"id\n1", "policy")
    assert caught.value.code == "source_format_unsupported"


def test_upload_size_is_read_with_a_hard_bound(monkeypatch):
    uploaded = SimpleNamespace(name="notes.txt")
    uploaded.read = lambda size: b"x" * size
    monkeypatch.setattr(
        harness_sources,
        "_require_import_basis",
        lambda *args: harness_sources.drafts.NO_DRAFT,
    )
    with pytest.raises(HostedHarnessError) as caught:
        harness_sources.prepare_upload_import(
            SimpleNamespace(),
            uploaded,
            purpose=None,
            expected_environment_version_id="version",
            expected_draft={"id": None, "revision": 0},
        )
    assert caught.value.code == "source_limit_exceeded"


def test_valid_multisheet_and_malformed_workbooks_have_distinct_actionable_results():
    from openpyxl import Workbook

    book = Workbook()
    book.active.append(["id"])
    book.active.append(["001"])
    body = io.BytesIO()
    book.save(body)
    assert harness_sources._spreadsheet_as_csv(body.getvalue()) == b"id\r\n001\r\n"
    book.create_sheet("Plan B")
    body = io.BytesIO()
    book.save(body)
    with pytest.raises(HostedHarnessError) as ambiguous:
        harness_sources._spreadsheet_as_csv(body.getvalue())
    assert ambiguous.value.code == "source_workbook_needs_repair"
    assert "separate CSV" in ambiguous.value.message
    with pytest.raises(HostedHarnessError) as corrupt:
        harness_sources._spreadsheet_as_csv(b"not a workbook")
    assert corrupt.value.code == "source_workbook_invalid"


def test_upload_batch_has_a_total_size_limit(monkeypatch):
    monkeypatch.setattr(harness_sources, "MAX_SELECTION_BYTES", 3)
    monkeypatch.setattr(
        harness_sources,
        "_require_import_basis",
        lambda *args: harness_sources.drafts.NO_DRAFT,
    )
    uploads = [io.BytesIO(b"aa"), io.BytesIO(b"bb")]
    uploads[0].name = "first.txt"
    uploads[1].name = "second.txt"

    with pytest.raises(HostedHarnessError) as caught:
        harness_sources.prepare_upload_import(
            SimpleNamespace(),
            uploads,
            purpose=None,
            expected_environment_version_id="version",
            expected_draft={"id": None, "revision": 0},
        )

    assert caught.value.code == "source_limit_exceeded"
    assert "second.txt" in caught.value.message


def _workbook_bytes(row_count: int = 300, width: int = 100) -> bytes:
    from openpyxl import Workbook

    book = Workbook(write_only=True)
    sheet = book.create_sheet()
    sheet.append(["payload"])
    cell = "a" * width
    for _ in range(row_count):
        sheet.append([cell])
    body = io.BytesIO()
    book.save(body)
    book.close()
    return body.getvalue()


def _staged_doc(name: str, body: bytes) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid4(),
        name=name,
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        object_key=f"uploads/{name}",
        size=len(body),
        sha256=hashlib.sha256(body).hexdigest(),
    )


def test_capture_documents_bounds_converted_spreadsheet_batch_before_next_file(
    monkeypatch,
):
    raw_book = _workbook_bytes(row_count=300, width=100)
    one_csv = harness_sources._spreadsheet_as_csv(raw_book)
    assert len(raw_book) * 6 < len(one_csv) * 2
    docs = [_staged_doc(f"sheet-{i}.xlsx", raw_book) for i in range(6)]
    owner = SimpleNamespace(organization="org-1", workspace_id="ws-1")
    read_keys: list[str] = []

    def fake_read(key: str) -> bytes:
        read_keys.append(key)
        return raw_book

    monkeypatch.setattr(
        "simulate.services.harness_designs._documents", lambda *args, **kwargs: docs
    )
    monkeypatch.setattr(harness_sources, "read_private", fake_read)
    monkeypatch.setattr(harness_sources, "MAX_SELECTION_BYTES", len(one_csv) * 2 + 500)

    with pytest.raises(HostedHarnessError) as caught:
        harness_sources.capture_documents(owner, [str(doc.id) for doc in docs])

    assert caught.value.code == "source_limit_exceeded"
    assert caught.value.status_code == 413
    assert "sheet-2.xlsx" in caught.value.message
    assert caught.value.as_dict()["details"]["file_name"] == "sheet-2.xlsx"
    assert len(read_keys) == 3

    read_keys.clear()
    monkeypatch.setattr(harness_sources, "MAX_SELECTION_BYTES", len(one_csv) * 2)

    with pytest.raises(HostedHarnessError) as exact_caught:
        harness_sources.capture_documents(owner, [str(doc.id) for doc in docs])

    assert exact_caught.value.code == "source_limit_exceeded"
    assert exact_caught.value.status_code == 413
    assert "sheet-2.xlsx" in exact_caught.value.message
    assert exact_caught.value.as_dict()["details"]["file_name"] == "sheet-2.xlsx"
    assert len(read_keys) == 2


def test_spreadsheet_as_csv_rejects_oversized_expanded_workbook_before_loading(
    monkeypatch,
):
    raw_book = _workbook_bytes(row_count=40, width=40)
    monkeypatch.setattr(
        harness_sources, "ENVIRONMENT_WORKBOOK_MAX_EXPANDED_BYTES", len(raw_book) + 1
    )
    loader = Mock(wraps=spreadsheet_reader.load_workbook)
    monkeypatch.setattr(spreadsheet_reader, "load_workbook", loader)

    with pytest.raises(HostedHarnessError) as caught:
        harness_sources._spreadsheet_as_csv(raw_book, file_name="oversized.xlsx")

    assert caught.value.code == "source_limit_exceeded"
    assert caught.value.status_code == 413
    assert "oversized.xlsx" in caught.value.message
    loader.assert_not_called()


def test_spreadsheet_as_csv_accepts_workbook_above_dataset_row_limit():
    raw_book = _workbook_bytes(row_count=50_000, width=1)
    converted = harness_sources._spreadsheet_as_csv(
        raw_book, file_name="large-environment.xlsx"
    )
    assert len(converted.splitlines()) == 50_001


def test_spreadsheet_as_csv_rejects_oversized_shared_strings_before_loading(
    monkeypatch,
):
    base_book = _workbook_bytes(row_count=5, width=10)
    entries = "".join(f"<si><t>entry-{i}-{'x' * 40}</t></si>" for i in range(60))
    sst_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        f'count="60" uniqueCount="60">{entries}</sst>'
    ).encode()
    buf = io.BytesIO()
    with ZipFile(io.BytesIO(base_book)) as src, ZipFile(buf, "w") as dst:
        for part in src.infolist():
            dst.writestr(part.filename, src.read(part))
        dst.writestr("xl/sharedStrings.xml", sst_xml)

    monkeypatch.setattr(
        harness_sources,
        "ENVIRONMENT_WORKBOOK_MAX_SHARED_STRINGS_BYTES",
        len(sst_xml) - 1,
    )
    loader = Mock(wraps=spreadsheet_reader.load_workbook)
    monkeypatch.setattr(spreadsheet_reader, "load_workbook", loader)

    with pytest.raises(HostedHarnessError) as caught:
        harness_sources._spreadsheet_as_csv(
            buf.getvalue(), file_name="wide-strings.xlsx"
        )

    assert caught.value.code == "source_limit_exceeded"
    assert caught.value.status_code == 413
    assert "wide-strings.xlsx" in caught.value.message
    loader.assert_not_called()


def test_check_batch_counts_converted_content_size(monkeypatch):
    monkeypatch.setattr(harness_sources, "MAX_SELECTION_BYTES", 500)
    items = [
        CapturedKnowledgeBaseSource(
            source_id=f"src_{i}",
            filename=f"source-{i}.csv",
            media_type="text/csv",
            role="seed_records",
            content=b"a" * 300,
            original_content=b"x" * 20,
            origin={},
        )
        for i in range(2)
    ]

    with pytest.raises(HostedHarnessError) as caught:
        harness_source_reviews._check_batch(items)

    assert caught.value.code == "source_limit_exceeded"
    assert caught.value.status_code == 413
