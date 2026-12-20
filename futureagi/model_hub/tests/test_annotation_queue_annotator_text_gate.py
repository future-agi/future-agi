"""Annotation queue item list and annotate-detail serve annotator text as the
item's content is served.

Annotation values (including URLs stored as JSON object keys), score notes,
earlier score values (``value_history``), item notes, span notes, review notes,
review comments, and review thread comments pass through
``SourceRecordingGate.served_text`` / ``SourceRecordingGate.served_scores`` on
both the queue item list and annotate-detail surfaces.
"""

from __future__ import annotations

import pytest
from rest_framework import status

from model_hub.models.annotation_queues import (
    AnnotationQueueLabel,
    QueueItemNote,
    QueueItemReviewComment,
    QueueItemReviewThread,
)
from model_hub.models.choices import QueueItemSourceType
from model_hub.models.score import Score
from model_hub.tests.test_annotation_advanced_api import (
    QUEUE_URL,
    _create_label,
)
from model_hub.tests.test_annotation_queue_recording_gate import (
    ANNOTATION_URLS,
    KINDS,
    RESOURCES,
    _assert_annotation_text,
    _quoted,
    _text,
    _unwrap,
)
from tracer.tests.test_recording_responses_tracer import _with_docs
from tracer.tests.test_simulation_call_recordings import (
    linked_attributes,
    linked_call,
)

pytest_plugins = ("model_hub.tests.test_annotation_queue_recording_gate",)
pytestmark = pytest.mark.django_db

KEY_URL = "https://notes.example.test/key-entry"
HISTORY_URL = "https://notes.example.test/earlier-value"
HISTORY_KEY_URL = "https://notes.example.test/earlier-key"
COMMENT_URL = "https://notes.example.test/review-comment"
METADATA_URL = "https://notes.example.test/metadata-value"
METADATA_KEY_URL = "https://notes.example.test/metadata-key"


def _seed_annotated_surfaces(seed, organization, workspace, user, level, kind):
    call = linked_call(organization, workspace, level)
    queue, item, span, _ = seed(
        kind, _with_docs(linked_attributes(call.id)), resources=RESOURCES
    )
    label = _create_label(organization, workspace, name="Remark", label_type="text")
    AnnotationQueueLabel.objects.create(queue=queue, label=label, order=1)
    source = (
        {
            "source_type": QueueItemSourceType.OBSERVATION_SPAN.value,
            "observation_span_id": span.id,
        }
        if kind == "span"
        else {
            "source_type": QueueItemSourceType.TRACE.value,
            "trace_id": span.trace_id,
        }
    )
    Score.objects.create(
        queue_item=item,
        label=label,
        annotator=user,
        value={
            "text": _quoted("value"),
            KEY_URL: "Checked key entry",
        },
        value_history=[
            {
                "value": {
                    "text": f"Checked {HISTORY_URL} earlier",
                    HISTORY_KEY_URL: "Checked earlier key",
                },
                "updated_at": "2026-01-01T00:00:00Z",
            }
        ],
        notes=_quoted("score notes"),
        organization=organization,
        workspace=workspace,
        **source,
    )
    QueueItemNote.objects.create(
        queue_item=item,
        annotator=user,
        notes=_quoted("item notes"),
        organization=organization,
        workspace=workspace,
    )
    item.review_notes = _quoted("review notes")
    item.metadata = {
        "summary": f"Checked {METADATA_URL} metadata",
        METADATA_KEY_URL: "Checked metadata key",
    }
    item.save(update_fields=["review_notes", "metadata"])

    thread = QueueItemReviewThread.objects.create(
        queue_item=item,
        organization=organization,
        workspace=workspace,
        created_by=user,
        action=QueueItemReviewComment.ACTION_COMMENT,
        scope=QueueItemReviewThread.SCOPE_ITEM,
    )
    QueueItemReviewComment.objects.create(
        queue_item=item,
        thread=thread,
        organization=organization,
        workspace=workspace,
        reviewer=user,
        action=QueueItemReviewComment.ACTION_COMMENT,
        comment=f"Checked {COMMENT_URL} comment",
    )
    return queue, item


def _listed_row(auth_client, queue):
    response = auth_client.get(f"{QUEUE_URL}{queue.id}/items/")
    assert response.status_code == status.HTTP_200_OK, response.data
    data = _unwrap(response.data)
    results = data["results"] if isinstance(data, dict) else data
    (row,) = results
    return row


@pytest.mark.parametrize(("level", "kept"), [("traces", False), ("full", True)])
@pytest.mark.parametrize("kind", KINDS)
def test_item_list_serves_annotator_text_as_item_content(
    seed, auth_client, organization, workspace, user, kind, level, kept
):
    queue, _ = _seed_annotated_surfaces(
        seed, organization, workspace, user, level, kind
    )

    row = _listed_row(auth_client, queue)
    _assert_annotation_text(row["review_notes"], ("review notes",), kept)
    metadata_text = _text(row["metadata"])
    assert "Checked" in metadata_text
    assert (METADATA_URL in metadata_text) is kept
    assert (METADATA_KEY_URL in metadata_text) is kept
    if not kept:
        assert "://" not in metadata_text


@pytest.mark.parametrize("kind", KINDS)
def test_item_list_withholds_annotator_text_when_no_verdict_is_reached(
    seed, auth_client, organization, workspace, user, monkeypatch, kind
):
    queue, _ = _seed_annotated_surfaces(
        seed, organization, workspace, user, "full", kind
    )

    def down(*_args, **_kwargs):
        raise RuntimeError("trace store unavailable")

    monkeypatch.setattr("tracer.services.simulation_recordings.evidence_execute", down)

    row = _listed_row(auth_client, queue)
    assert "://" not in _text(row["source_preview"])
    assert "://" not in _text(row["review_notes"])
    assert "://" not in _text(row["metadata"])
    assert "Checked" in row["review_notes"]


@pytest.mark.parametrize(("level", "kept"), [("traces", False), ("full", True)])
@pytest.mark.parametrize("kind", KINDS)
def test_annotate_detail_serves_annotator_text_as_item_content(
    seed, auth_client, organization, workspace, user, kind, level, kept
):
    queue, item = _seed_annotated_surfaces(
        seed, organization, workspace, user, level, kind
    )

    response = auth_client.get(
        f"{QUEUE_URL}{queue.id}/items/{item.id}/annotate-detail/"
    )

    assert response.status_code == status.HTTP_200_OK, response.data
    payload = response.data["result"]

    annotations_text = _text(payload["annotations"])
    _assert_annotation_text(annotations_text, ("value", "score notes"), kept)
    assert (KEY_URL in annotations_text) is kept
    assert (HISTORY_URL in annotations_text) is kept
    assert (HISTORY_KEY_URL in annotations_text) is kept

    _assert_annotation_text(payload["item"]["review_notes"], ("review notes",), kept)
    _assert_annotation_text(payload["existing_notes"], ("item notes",), kept)
    _assert_annotation_text(_text(payload["span_notes"]), ("item notes",), kept)

    comments_text = _text(payload["review_comments"])
    threads_text = _text(payload["review_threads"])
    assert "Checked" in comments_text
    assert "Checked" in threads_text
    assert (COMMENT_URL in comments_text) is kept
    assert (COMMENT_URL in threads_text) is kept
    if not kept:
        assert "://" not in comments_text
        assert "://" not in threads_text
        assert ANNOTATION_URLS["review notes"] not in _text(payload)


@pytest.mark.parametrize("kind", KINDS)
def test_annotate_detail_returns_unavailable_when_no_verdict_is_reached(
    seed, auth_client, organization, workspace, user, monkeypatch, kind
):
    queue, item = _seed_annotated_surfaces(
        seed, organization, workspace, user, "full", kind
    )

    def down(*_args, **_kwargs):
        raise RuntimeError("trace store unavailable")

    monkeypatch.setattr("tracer.services.simulation_recordings.evidence_execute", down)

    response = auth_client.get(
        f"{QUEUE_URL}{queue.id}/items/{item.id}/annotate-detail/"
    )

    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE, response.data
    assert "://" not in _text(response.data)
