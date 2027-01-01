"""Shared reopen rule for approved annotation queue items when answers change."""

from __future__ import annotations

from typing import Any

from model_hub.models.annotation_queues import QueueItem
from model_hub.models.choices import QueueItemStatus


def is_changed_answer(own_values: list[Any], value: Any) -> bool:
    """Whether ``value`` differs from the current one (see ``_own_values``)."""
    if not own_values:
        return True
    current = own_values[0]
    return bool(current != value) or type(current) is not type(value)


def reopen_approved_item(queue_item: QueueItem | None) -> None:
    """Take back an approval once an answer it covered has changed.

    The item goes to the reviewers again if it still has all its answers, as
    when an annotator completes it. Else it is work to do, as after a DELETE.
    """
    from model_hub.views.annotation_queues import (
        _item_has_required_label_coverage,
        _scores_for_queue_item,
    )

    if queue_item is None or queue_item.review_status != "approved":
        return
    queue = queue_item.queue
    annotators = (
        _scores_for_queue_item(queue_item).values("annotator").distinct().count()
    )
    required = max(int(queue.annotations_required or 1), 1)
    has_coverage = _item_has_required_label_coverage(queue_item)
    is_answered = annotators >= required and has_coverage
    if queue.requires_review or not is_answered:
        queue_item.status = QueueItemStatus.IN_PROGRESS.value
    queue_item.review_status = (
        "pending_review" if queue.requires_review and is_answered else None
    )
    queue_item.reviewed_by = None
    queue_item.reviewed_at = None
    queue_item.save(
        update_fields=[
            "status",
            "review_status",
            "reviewed_by",
            "reviewed_at",
            "updated_at",
        ]
    )
