"""The Updated time the dataset list shows, moved by changes in the rows."""

from django.db import transaction
from django.utils import timezone

from model_hub.models.develop_dataset import Dataset


def mark_dataset_updated(dataset_id):
    """Move the dataset's Updated time after its rows or cells changed.

    A mass edit is one request for every cell, often from several people at once.
    So this writes once a minute at most, which is as exact as the list compares it,
    and passes over a dataset that something else is writing instead of waiting.
    """
    now = timezone.now()
    due = Dataset.no_workspace_objects.filter(
        pk=dataset_id, updated_at__lt=now.replace(second=0, microsecond=0)
    )
    if not due.exists():
        return
    with transaction.atomic():
        free = due.select_for_update(no_key=True, skip_locked=True)
        if free.values_list("pk", flat=True).first():
            due.update(updated_at=now)
