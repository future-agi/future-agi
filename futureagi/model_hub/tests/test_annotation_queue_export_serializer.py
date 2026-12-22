"""Unit tests for the typed nested annotation-queue export response serializers."""

from __future__ import annotations

from model_hub.serializers.annotation_queues import (
    QueueExportAnnotationSerializer,
    QueueExportAnnotationsResponseSerializer,
    QueueExportReviewSerializer,
    QueueExportRowSerializer,
)


def _sample_export_row(*, source=None, evals=None) -> dict:
    return {
        "item_id": "11111111-1111-1111-1111-111111111111",
        "source_type": "call_execution",
        "source_id": "22222222-2222-2222-2222-222222222222",
        "status": "completed",
        "order": 0,
        "review": {
            "requires_review": True,
            "status": "approved",
            "notes": "Looks good",
            "reviewed_at": "2026-12-20T10:00:00+00:00",
            "reviewed_by_id": "33333333-3333-3333-3333-333333333333",
            "reviewed_by_name": "Reviewer",
            "reviewed_by_email": "reviewer@example.com",
        },
        "item_notes": "Checked call transcript",
        "annotations": [
            {
                "label_id": "44444444-4444-4444-4444-444444444444",
                "label_name": "Accuracy",
                "value": 1.0,
                "notes": "",
                "annotator_id": "55555555-5555-5555-5555-555555555555",
                "annotator_name": "Annotator",
                "annotator_email": "annotator@example.com",
                "score_source": "human",
                "created_at": "2026-12-20T09:00:00+00:00",
                "updated_at": "2026-12-20T09:05:00+00:00",
            }
        ],
        "annotation_metrics": {
            "Accuracy": {
                "label_id": "44444444-4444-4444-4444-444444444444",
                "label_name": "Accuracy",
                "value": 1.0,
                "notes": "",
                "annotator_id": "55555555-5555-5555-5555-555555555555",
                "annotator_name": "Annotator",
                "annotator_email": "annotator@example.com",
                "score_source": "human",
                "created_at": "2026-12-20T09:00:00+00:00",
                "updated_at": "2026-12-20T09:05:00+00:00",
            }
        },
        "evals": evals
        if evals is not None
        else {
            "Hallucination": {
                "score": 0.95,
                "explanation": "Grounded",
                "tags": [],
                "error": False,
                "error_message": None,
                "created_at": "2026-12-20T08:00:00+00:00",
            }
        },
        "source": source
        if source is not None
        else {"call_id": "22222222-2222-2222-2222-222222222222", "transcript": []},
    }


def test_export_response_serializer_uses_nested_row_serializer():
    serializer = QueueExportAnnotationsResponseSerializer()
    result_field = serializer.fields["result"]
    assert isinstance(result_field.child, QueueExportRowSerializer)
    row_fields = result_field.child.fields
    assert isinstance(row_fields["review"], QueueExportReviewSerializer)
    assert isinstance(row_fields["annotations"].child, QueueExportAnnotationSerializer)


def test_export_response_serializer_accepts_full_and_gated_rows():
    gated_row = _sample_export_row(
        source={"content_unavailable": True, "reason": "recording_withheld"},
        evals={"Hallucination": [{"score": 1.0}, {"score": 0.5}]},
    )
    payload = {"status": True, "result": [_sample_export_row(), gated_row]}
    serializer = QueueExportAnnotationsResponseSerializer(data=payload)
    assert serializer.is_valid(), serializer.errors
    assert len(serializer.validated_data["result"]) == 2
    assert (
        serializer.validated_data["result"][1]["source"]["content_unavailable"] is True
    )


def test_export_response_serializer_rejects_missing_required_row_fields():
    serializer = QueueExportAnnotationsResponseSerializer(
        data={"status": True, "result": [{"item_id": "only-id"}]}
    )
    assert not serializer.is_valid()
    assert "result" in serializer.errors
