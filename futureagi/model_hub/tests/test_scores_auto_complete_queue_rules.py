"""Auto-completion from score saves honors annotations_required and requires_review."""

from types import SimpleNamespace

from model_hub.models.choices import QueueItemStatus
from model_hub.views import scores as scores_views


class _FakeQueueItem:
    def __init__(
        self,
        *,
        item_id,
        queue_id,
        status,
        annotations_required,
        requires_review,
    ):
        self.id = item_id
        self.queue_id = queue_id
        self.status = status
        self.review_status = None
        self.queue = SimpleNamespace(
            annotations_required=annotations_required,
            requires_review=requires_review,
        )
        self.saved_fields = []

    def save(self, update_fields=None):
        self.saved_fields.append(list(update_fields or []))


def _run_auto_complete(
    monkeypatch, *, qi, score_rows, required_label_ids, annotator_id
):
    monkeypatch.setattr(
        scores_views,
        "QueueItem",
        SimpleNamespace(
            objects=SimpleNamespace(
                filter=lambda **_kwargs: SimpleNamespace(
                    select_related=lambda *_args: [qi]
                )
            )
        ),
    )
    monkeypatch.setattr(
        scores_views,
        "Score",
        SimpleNamespace(
            objects=SimpleNamespace(
                filter=lambda **_kwargs: SimpleNamespace(
                    values_list=lambda *_args: score_rows
                )
            )
        ),
    )
    monkeypatch.setattr(
        "model_hub.models.annotation_queues.AnnotationQueueLabel",
        SimpleNamespace(
            objects=SimpleNamespace(
                filter=lambda **_kwargs: [
                    SimpleNamespace(queue_id=qi.queue_id, label_id=lid)
                    for lid in required_label_ids
                ]
            )
        ),
    )
    scores_views._auto_complete_queue_items(
        "trace",
        SimpleNamespace(pk="trace-1"),
        SimpleNamespace(id=annotator_id),
    )


def test_single_annotator_on_two_annotator_queue_stays_in_progress(monkeypatch):
    qi = _FakeQueueItem(
        item_id="qi-1",
        queue_id="q-1",
        status=QueueItemStatus.PENDING.value,
        annotations_required=2,
        requires_review=True,
    )
    _run_auto_complete(
        monkeypatch,
        qi=qi,
        score_rows=[("lbl-1", "qi-1", "user-a")],
        required_label_ids=["lbl-1"],
        annotator_id="user-a",
    )

    assert qi.status == QueueItemStatus.IN_PROGRESS.value
    assert qi.review_status is None
    assert qi.saved_fields == [["status", "updated_at"]]


def test_second_annotator_with_requires_review_moves_to_pending_review(monkeypatch):
    qi = _FakeQueueItem(
        item_id="qi-1",
        queue_id="q-1",
        status=QueueItemStatus.IN_PROGRESS.value,
        annotations_required=2,
        requires_review=True,
    )
    _run_auto_complete(
        monkeypatch,
        qi=qi,
        score_rows=[("lbl-1", "qi-1", "user-a"), ("lbl-1", "qi-1", "user-b")],
        required_label_ids=["lbl-1"],
        annotator_id="user-b",
    )

    assert qi.status == QueueItemStatus.IN_PROGRESS.value
    assert qi.review_status == "pending_review"
    assert qi.saved_fields == [["status", "review_status", "updated_at"]]


def test_enough_annotators_without_review_marks_completed(monkeypatch):
    qi = _FakeQueueItem(
        item_id="qi-1",
        queue_id="q-1",
        status=QueueItemStatus.IN_PROGRESS.value,
        annotations_required=2,
        requires_review=False,
    )
    _run_auto_complete(
        monkeypatch,
        qi=qi,
        score_rows=[("lbl-1", "qi-1", "user-a"), ("lbl-1", "qi-1", "user-b")],
        required_label_ids=["lbl-1"],
        annotator_id="user-b",
    )

    assert qi.status == QueueItemStatus.COMPLETED.value
    assert qi.review_status is None
    assert qi.saved_fields == [["status", "updated_at"]]


def test_partial_label_coverage_by_second_annotator_does_not_complete(monkeypatch):
    qi = _FakeQueueItem(
        item_id="qi-1",
        queue_id="q-1",
        status=QueueItemStatus.IN_PROGRESS.value,
        annotations_required=2,
        requires_review=False,
    )
    # user-a scored only lbl-1 of {lbl-1, lbl-2}; user-b scored both.
    _run_auto_complete(
        monkeypatch,
        qi=qi,
        score_rows=[
            ("lbl-1", "qi-1", "user-a"),
            ("lbl-1", "qi-1", "user-b"),
            ("lbl-2", "qi-1", "user-b"),
        ],
        required_label_ids=["lbl-1", "lbl-2"],
        annotator_id="user-b",
    )

    assert qi.status == QueueItemStatus.IN_PROGRESS.value
    assert qi.review_status is None
    assert qi.saved_fields == []
