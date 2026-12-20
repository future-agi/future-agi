"""Tests that source_content_unavailable names each unreadable uploaded file."""

import hashlib
import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from minio.error import S3Error

from simulate.services.harness_sources import capture_documents
from simulate.services.hosted_harness import HostedHarnessError


def _make_doc(
    name: str,
    *,
    content: bytes = b"hello",
    size: int | None = None,
    sha256: str | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(),
        name=name,
        content_type="application/pdf",
        object_key=f"uploads/{name}",
        size=len(content) if size is None else size,
        sha256=hashlib.sha256(content).hexdigest() if sha256 is None else sha256,
    )


def _s3_error(code: str) -> S3Error:
    return S3Error(
        code=code,
        message=code,
        resource="uploads/file",
        request_id="req-1",
        host_id="host-1",
        response=MagicMock(),
    )


def test_single_missing_upload_names_file_and_source_id() -> None:
    doc = _make_doc("refund-policy.pdf")
    owner = SimpleNamespace(organization="org-1", workspace_id="ws-1")

    with (
        patch("simulate.services.harness_designs._documents", return_value=[doc]),
        patch(
            "simulate.services.harness_sources.read_private",
            side_effect=_s3_error("NoSuchKey"),
        ),
        pytest.raises(HostedHarnessError) as exc_info,
    ):
        capture_documents(owner, [str(doc.id)])

    err = exc_info.value
    payload = err.as_dict()
    expected_source_id = f"src_{doc.id.hex}"
    assert err.status_code == 409
    assert payload["error"] == "source_content_unavailable"
    assert (
        payload["message"]
        == "We couldn't read refund-policy.pdf. Remove it or upload it again."
    )
    assert payload["details"] == {
        "source_id": expected_source_id,
        "file_name": "refund-policy.pdf",
        "unreadable_files": [
            {"source_id": expected_source_id, "file_name": "refund-policy.pdf"}
        ],
    }
    assert payload["diagnostics"][0]["span"]["source_id"] == expected_source_id


def test_multiple_unreadable_uploads_report_every_file() -> None:
    missing = _make_doc("refund-policy.pdf")
    corrupt = _make_doc("terms.docx", content=b"valid", sha256="0" * 64)
    owner = SimpleNamespace(organization="org-1", workspace_id="ws-1")

    def fake_read(key: str) -> bytes:
        if key == missing.object_key:
            raise _s3_error("NoSuchKey")
        return b"valid"

    with (
        patch(
            "simulate.services.harness_designs._documents",
            return_value=[missing, corrupt],
        ),
        patch(
            "simulate.services.harness_sources.read_private",
            side_effect=fake_read,
        ),
        pytest.raises(HostedHarnessError) as exc_info,
    ):
        capture_documents(owner, [str(missing.id), str(corrupt.id)])

    payload = exc_info.value.as_dict()
    assert payload["error"] == "source_content_unavailable"
    assert (
        payload["message"]
        == "We couldn't read refund-policy.pdf, terms.docx. "
        "Remove them or upload them again."
    )
    assert payload["details"]["unreadable_files"] == [
        {"source_id": f"src_{missing.id.hex}", "file_name": "refund-policy.pdf"},
        {"source_id": f"src_{corrupt.id.hex}", "file_name": "terms.docx"},
    ]
    assert len(payload["diagnostics"]) == 2


def test_storage_outage_remains_retryable_503() -> None:
    doc = _make_doc("refund-policy.pdf")
    owner = SimpleNamespace(organization="org-1", workspace_id="ws-1")

    with (
        patch("simulate.services.harness_designs._documents", return_value=[doc]),
        patch(
            "simulate.services.harness_sources.read_private",
            side_effect=_s3_error("InternalError"),
        ),
        pytest.raises(HostedHarnessError) as exc_info,
    ):
        capture_documents(owner, [str(doc.id)])

    assert exc_info.value.status_code == 503
    assert exc_info.value.code == "source_processor_unavailable"
    assert exc_info.value.retryable is True
