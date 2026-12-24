"""Tests for Wave 2D (W0-4): Mixed PDF + PNG / Audio design upload staging.

Verifies that when a design goes through source review (`receipt is not None`),
`design_launch_for()`:
- Keeps reviewed text/PDF/CSV/DOCX documents exclusively inside `PRIVATE_SNAPSHOT` (0600).
- Still stages raw uploaded sample media (`image/*` and `audio/*`) into `/work/documents`
  read-only (`chmod -R a-w /work/documents`) instead of silently dropping them.
- Preserves existing behavior when `receipt is None` (stages all documents into `/work/documents`)
  and when a reviewed design has zero media files (does not upload `DOCUMENTS_ARCHIVE`).
"""

from __future__ import annotations

import hashlib
import io
import tarfile
from uuid import uuid4

import pytest

from simulate.models import HostedHarnessJob
from simulate.services import harness_designs
from simulate.services.hosted_harness import create_hosted_job

_MINIMAL_PNG = (
    b"\x89PNG\r\n\x1a\n"
    b"\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde"
    b"\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0\x00\x00\x03\x01\x01\x00\x18\xdd\x8d\xb0"
    b"\x00\x00\x00\x00IEND\xaeB`\x82"
)
_MINIMAL_PDF = b"%PDF-1.4\n1 0 obj << /Type /Catalog >> endobj\n%%EOF\n"
_MINIMAL_WAV = b"RIFF\x24\x00\x00\x00WAVEfmt " + b"\x00" * 32


def _tar_members(archive_bytes: bytes) -> dict[str, bytes]:
    with tarfile.open(fileobj=io.BytesIO(archive_bytes), mode="r:gz") as archive:
        return {
            member.name: archive.extractfile(member).read()
            for member in archive.getmembers()
            if member.isfile()
        }


def _stub_private_storage(monkeypatch: pytest.MonkeyPatch) -> dict[str, bytes]:
    store: dict[str, bytes] = {}

    def fake_put(key: str, body: bytes, _content_type: str = "") -> None:
        store[key] = body

    def fake_read(key: str) -> bytes:
        return store[key]

    monkeypatch.setattr(harness_designs, "put_private", fake_put)
    monkeypatch.setattr(harness_designs, "read_private", fake_read)
    return store


@pytest.mark.django_db
def test_design_launch_mixed_pdf_and_png_with_receipt_stages_only_media_to_work_documents(
    organization, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stub_private_storage(monkeypatch)
    pdf_doc = harness_designs.store_design_document(
        organization,
        None,
        None,
        name="policy.pdf",
        body=_MINIMAL_PDF,
    )
    png_doc = harness_designs.store_design_document(
        organization,
        None,
        None,
        name="invoice_01.png",
        body=_MINIMAL_PNG,
    )
    wav_doc = harness_designs.store_design_document(
        organization,
        None,
        None,
        name="call_sample.wav",
        body=_MINIMAL_WAV,
    )

    payload = harness_designs.design_payload(
        organization,
        name="Mixed OCR Invoice Env",
        requirements="Extract invoice totals following the uploaded refund policy.",
        modality="ocr_document",
        source_selection={
            "document_ids": [str(pdf_doc.id), str(png_doc.id), str(wav_doc.id)],
            "document_purposes": {str(pdf_doc.id): "policy"},
            "knowledge_base": [],
        },
        personal_data_mode="synthetic_replace",
    )
    snapshot_bytes = b'{"snapshot": "reviewed-policy-only"}'
    snapshot_digest = "sha256:" + hashlib.sha256(snapshot_bytes).hexdigest()
    receipt = {
        "review_id": "rev-mixed-1",
        "snapshot_id": "snap-mixed-1",
        "snapshot_digest": snapshot_digest,
        "bindings": [
            {
                "source_id": "src-policy",
                "source_sha256": "sha256:" + pdf_doc.sha256,
                "parser_revision": "v1",
                "role": "policy",
                "origin": {
                    "kind": "upload",
                    "document_id": str(pdf_doc.id),
                    "original_sha256": "sha256:" + pdf_doc.sha256,
                },
            }
        ],
    }
    job, _ = create_hosted_job(
        organization,
        payload,
        idempotency_key=f"mixed-upload-{uuid4().hex[:8]}",
    )
    job.payload["metadata"]["design_source_pin"] = {
        "review_id": "rev-mixed-1",
        "id": "snap-mixed-1",
        "digest": snapshot_digest,
        "owner_id": str(job.id),
    }
    job.save(update_fields=["payload"])

    monkeypatch.setattr(
        "simulate.services.harness_source_reviews.accepted_source_snapshot",
        lambda review_id, owner, owner_kind: (snapshot_bytes, receipt),
    )

    launch = harness_designs.design_launch_for(job)
    assert launch is not None
    assert launch.receipt == receipt
    uploads = dict(launch.uploads)

    # Reviewed PDF lives in PRIVATE_SNAPSHOT (0600), NEVER in /work/documents.
    assert uploads[harness_designs.PRIVATE_SNAPSHOT] == snapshot_bytes
    assert f"chmod 0600 {harness_designs.PRIVATE_SNAPSHOT}" in launch.prepare_command

    # Raw PNG and WAV media samples ARE archived & extracted read-only into /work/documents.
    assert harness_designs.DOCUMENTS_ARCHIVE in uploads
    members = _tar_members(uploads[harness_designs.DOCUMENTS_ARCHIVE])
    assert sorted(members.keys()) == ["call_sample.wav", "invoice_01.png"]
    assert members["invoice_01.png"] == _MINIMAL_PNG
    assert members["call_sample.wav"] == _MINIMAL_WAV
    assert "policy.pdf" not in members
    assert "chmod -R a-w /work/documents" in launch.prepare_command


@pytest.mark.django_db
def test_design_launch_pdf_only_with_receipt_does_not_upload_documents_archive(
    organization, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stub_private_storage(monkeypatch)
    pdf_doc = harness_designs.store_design_document(
        organization,
        None,
        None,
        name="policy.pdf",
        body=_MINIMAL_PDF,
    )
    payload = harness_designs.design_payload(
        organization,
        name="PDF Only Design",
        requirements="Follow the policy.",
        modality="chat",
        source_selection={
            "document_ids": [str(pdf_doc.id)],
            "document_purposes": {str(pdf_doc.id): "policy"},
            "knowledge_base": [],
        },
    )
    snapshot_bytes = b'{"snapshot": "pdf-only"}'
    snapshot_digest = "sha256:" + hashlib.sha256(snapshot_bytes).hexdigest()
    receipt = {
        "review_id": "rev-pdf-only",
        "snapshot_id": "snap-pdf-only",
        "snapshot_digest": snapshot_digest,
        "bindings": [],
    }
    job, _ = create_hosted_job(
        organization,
        payload,
        idempotency_key=f"pdf-only-{uuid4().hex[:8]}",
    )
    job.payload["metadata"]["design_source_pin"] = {
        "review_id": "rev-pdf-only",
        "id": "snap-pdf-only",
        "digest": snapshot_digest,
        "owner_id": str(job.id),
    }
    job.save(update_fields=["payload"])
    monkeypatch.setattr(
        "simulate.services.harness_source_reviews.accepted_source_snapshot",
        lambda review_id, owner, owner_kind: (snapshot_bytes, receipt),
    )

    launch = harness_designs.design_launch_for(job)
    assert launch is not None
    uploads = dict(launch.uploads)
    assert harness_designs.PRIVATE_SNAPSHOT in uploads
    assert harness_designs.DOCUMENTS_ARCHIVE not in uploads


@pytest.mark.django_db
def test_design_launch_media_only_without_receipt_stages_all_documents_and_keeps_personal_data_mode(
    organization, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stub_private_storage(monkeypatch)
    png_doc = harness_designs.store_design_document(
        organization,
        None,
        None,
        name="invoice_only.png",
        body=_MINIMAL_PNG,
    )
    payload = harness_designs.design_payload(
        organization,
        name="Media Only OCR",
        requirements="Match sample invoice style.",
        modality="ocr_document",
        document_ids=[str(png_doc.id)],
        personal_data_mode="none",
    )
    assert payload["metadata"]["design"]["personal_data_mode"] == "none"

    job = HostedHarnessJob(organization=organization, payload=payload)
    launch = harness_designs.design_launch_for(job)
    assert launch is not None
    assert launch.receipt is None
    uploads = dict(launch.uploads)
    assert harness_designs.PRIVATE_SNAPSHOT not in uploads
    assert harness_designs.DOCUMENTS_ARCHIVE in uploads
    members = _tar_members(uploads[harness_designs.DOCUMENTS_ARCHIVE])
    assert list(members.keys()) == ["invoice_only.png"]
    assert members["invoice_only.png"] == _MINIMAL_PNG


@pytest.mark.django_db
def test_p1_13_continued_payload_persists_and_stages_additional_document_ids(
    organization, monkeypatch: pytest.MonkeyPatch
) -> None:
    from simulate.models import HostedHarnessConversation
    from simulate.serializers.harness_release import (
        HarnessDesignContinueRequestSerializer,
    )

    _stub_private_storage(monkeypatch)
    first_png = harness_designs.store_design_document(
        organization, None, None, name="first_sample.png", body=_MINIMAL_PNG
    )
    second_png = harness_designs.store_design_document(
        organization, None, None, name="second_sample.png", body=_MINIMAL_PNG
    )

    # Serializer accepts optional document_ids cleanly.
    ser = HarnessDesignContinueRequestSerializer(
        data={
            "idempotency_key": "continue-with-docs-1",
            "document_ids": [str(second_png.id)],
        }
    )
    assert ser.is_valid(), ser.errors
    assert ser.validated_data["document_ids"] == [second_png.id]

    payload = harness_designs.design_payload(
        organization,
        name="Synthetic OCR Continue",
        requirements="Match sample invoice layouts.",
        modality="ocr_document",
        document_ids=[str(first_png.id)],
        personal_data_mode="none",
    )
    job, _ = create_hosted_job(
        organization,
        payload,
        idempotency_key=f"continue-doc-{uuid4().hex[:8]}",
    )
    job.state = HostedHarnessJob.State.FAILED
    job.failure = {"code": "design_waiting"}
    job.save(update_fields=["state", "failure"])
    HostedHarnessConversation.no_workspace_objects.update_or_create(
        job=job,
        defaults={
            "organization": organization,
            "latest_workspace_object_key": "checkpoints/design-1.tar.gz",
        },
    )

    next_payload = harness_designs.continued_payload(
        organization,
        job,
        document_ids=[str(second_png.id)],
    )
    doc_names = [d["name"] for d in next_payload["metadata"]["design"]["documents"]]
    assert doc_names == ["first_sample.png", "second_sample.png"]

    empty_checkpoint = io.BytesIO()
    with tarfile.open(fileobj=empty_checkpoint, mode="w:gz"):
        pass
    monkeypatch.setattr(
        "simulate.services.hosted_harness_conversation.load_workspace_archive",
        lambda _conv: empty_checkpoint.getvalue(),
    )
    next_job = HostedHarnessJob(organization=organization, payload=next_payload)
    launch = harness_designs.design_launch_for(next_job)
    assert launch is not None
    uploads = dict(launch.uploads)
    members = _tar_members(uploads[harness_designs.DOCUMENTS_ARCHIVE])
    assert sorted(members.keys()) == ["first_sample.png", "second_sample.png"]


@pytest.mark.django_db
def test_p2_32_duplicate_media_names_with_source_selection_rejected_at_create(
    organization, monkeypatch: pytest.MonkeyPatch
) -> None:
    from simulate.services.hosted_harness import HostedHarnessError

    _stub_private_storage(monkeypatch)
    img1 = harness_designs.store_design_document(
        organization, None, None, name="dup_invoice.png", body=_MINIMAL_PNG
    )
    img2 = harness_designs.store_design_document(
        organization, None, None, name="dup_invoice.png", body=_MINIMAL_PNG
    )
    with pytest.raises(HostedHarnessError) as exc_info:
        harness_designs.design_payload(
            organization,
            name="Dup Media Design",
            requirements="Extract fields.",
            modality="ocr_document",
            source_selection={
                "document_ids": [str(img1.id), str(img2.id)],
                "document_purposes": {},
                "knowledge_base": [],
            },
        )
    assert exc_info.value.code == "design_documents_duplicate_name"


@pytest.mark.django_db
def test_p1_13_continue_with_new_documents_on_source_reviewed_design_raises_409_source_review_required(
    organization, monkeypatch: pytest.MonkeyPatch
) -> None:
    from simulate.models import HostedHarnessConversation
    from simulate.services.hosted_harness import HostedHarnessError

    _stub_private_storage(monkeypatch)
    reviewed_pdf = harness_designs.store_design_document(
        organization, None, None, name="policy.pdf", body=_MINIMAL_PDF
    )
    extra_png = harness_designs.store_design_document(
        organization, None, None, name="extra_sample.png", body=_MINIMAL_PNG
    )
    payload = harness_designs.design_payload(
        organization,
        name="Source Reviewed Continue",
        requirements="Follow the uploaded refund policy.",
        modality="ocr_document",
        source_selection={
            "document_ids": [str(reviewed_pdf.id)],
            "document_purposes": {str(reviewed_pdf.id): "policy"},
            "knowledge_base": [],
        },
        personal_data_mode="synthetic_replace",
    )
    job, _ = create_hosted_job(
        organization,
        payload,
        idempotency_key=f"reviewed-continue-{uuid4().hex[:8]}",
    )
    job.state = HostedHarnessJob.State.FAILED
    job.failure = {"code": "design_waiting"}
    job.payload["metadata"]["design_source_pin"] = {
        "review_id": "rev-approved-1",
        "id": "snap-approved-1",
        "digest": "sha256:" + "a" * 64,
        "owner_id": str(job.id),
    }
    job.payload["metadata"]["source_review_id"] = "rev-approved-1"
    job.save(update_fields=["state", "failure", "payload"])
    HostedHarnessConversation.no_workspace_objects.update_or_create(
        job=job,
        defaults={
            "organization": organization,
            "latest_workspace_object_key": "checkpoints/reviewed-design.tar.gz",
        },
    )

    # Appending a new unreviewed document to a source-reviewed design MUST fail with 409.
    with pytest.raises(HostedHarnessError) as exc_info:
        harness_designs.continued_payload(
            organization,
            job,
            document_ids=[str(extra_png.id)],
        )
    assert exc_info.value.status_code == 409
    assert exc_info.value.code == "source_review_required"

    # Continuing with no new documents (or only already-reviewed IDs) still works cleanly.
    resumed = harness_designs.continued_payload(
        organization,
        job,
        document_ids=[str(reviewed_pdf.id)],
    )
    assert resumed["metadata"]["design_source_pin"]["review_id"] == "rev-approved-1"
    assert [d["id"] for d in resumed["metadata"]["design"]["documents"]] == [
        str(reviewed_pdf.id)
    ]
