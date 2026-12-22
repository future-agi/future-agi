"""Report and optionally clean up default annotation queues and items whose
organization does not match their scope or parent queue.

Defaults to dry-run (read-only) mode and outputs a JSON report. Pass ``--apply``
to soft-delete mismatched default queues (along with their active items) and
mismatched queue items so subsequent score creation on the affected scope
succeeds.
"""

from __future__ import annotations

import json

from django.core.management.base import BaseCommand
from django.db import transaction
from django.db.models import F, Q
from django.utils import timezone

from model_hub.models.annotation_queues import AnnotationQueue, QueueItem


def find_mismatched_default_queues():
    """Return active default queues whose organization differs from their scope."""
    mismatch = (
        Q(project__isnull=False) & ~Q(organization_id=F("project__organization_id"))
    ) | (
        Q(dataset__isnull=False) & ~Q(organization_id=F("dataset__organization_id"))
    ) | (
        Q(agent_definition__isnull=False)
        & ~Q(organization_id=F("agent_definition__organization_id"))
    )
    return AnnotationQueue.no_workspace_objects.filter(
        is_default=True,
        deleted=False,
    ).filter(mismatch)


def find_mismatched_queue_items():
    """Return active queue items whose organization differs from queue or scope."""
    mismatch = (
        ~Q(organization_id=F("queue__organization_id"))
        | (Q(project__isnull=False) & ~Q(organization_id=F("project__organization_id")))
        | (
            Q(dataset_row__isnull=False)
            & ~Q(organization_id=F("dataset_row__dataset__organization_id"))
        )
        | (
            Q(call_execution__isnull=False)
            & Q(call_execution__test_execution__isnull=False)
            & Q(call_execution__test_execution__run_test__isnull=False)
            & ~Q(
                organization_id=F(
                    "call_execution__test_execution__run_test__organization_id"
                )
            )
        )
        | (
            Q(prototype_run__isnull=False)
            & ~Q(organization_id=F("prototype_run__organization_id"))
        )
    )
    return QueueItem.no_workspace_objects.filter(deleted=False).filter(mismatch)


def cleanup_mismatched_default_queues(*, apply: bool = False) -> dict:
    """Audit (and when ``apply=True``, soft-delete) mismatched default queues and items.

    Soft-deleting a mismatched default queue clears its partial unique slot
    (``unique_default_queue_per_project`` / ``_dataset`` / ``_agent``) while
    preserving the row for audit history. Active items on those queues and any
    other active items whose organization disagrees with their queue or source
    are also soft-deleted.
    """
    queue_ids = list(
        find_mismatched_default_queues().order_by("pk").values_list("pk", flat=True)
    )
    item_ids = list(
        find_mismatched_queue_items().order_by("pk").values_list("pk", flat=True)
    )
    cascade_item_ids = (
        list(
            QueueItem.no_workspace_objects.filter(
                deleted=False, queue_id__in=queue_ids
            )
            .exclude(pk__in=item_ids)
            .order_by("pk")
            .values_list("pk", flat=True)
        )
        if queue_ids
        else []
    )

    report = {
        "apply": apply,
        "mismatched_default_queues": len(queue_ids),
        "mismatched_queue_items": len(item_ids),
        "cascade_queue_items": len(cascade_item_ids),
        "queue_ids": [str(pk) for pk in queue_ids],
        "item_ids": [str(pk) for pk in item_ids],
        "cascade_item_ids": [str(pk) for pk in cascade_item_ids],
        "cleaned_queues": 0,
        "cleaned_items": 0,
    }

    if not apply or (not queue_ids and not item_ids):
        return report

    now = timezone.now()
    all_item_ids = list(dict.fromkeys([*item_ids, *cascade_item_ids]))
    with transaction.atomic():
        if all_item_ids:
            report["cleaned_items"] = QueueItem.no_workspace_objects.filter(
                pk__in=all_item_ids, deleted=False
            ).update(deleted=True, deleted_at=now)
        if queue_ids:
            report["cleaned_queues"] = AnnotationQueue.no_workspace_objects.filter(
                pk__in=queue_ids, deleted=False
            ).update(deleted=True, deleted_at=now)

    return report


class Command(BaseCommand):
    help = (
        "Report (default dry-run) or soft-delete default annotation queues and "
        "queue items whose organization does not match their scope or queue."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--apply",
            action="store_true",
            default=False,
            help="Soft-delete mismatched rows (omit for read-only dry-run report).",
        )

    def handle(self, *args, **options):
        report = cleanup_mismatched_default_queues(apply=bool(options["apply"]))
        self.stdout.write(json.dumps(report, indent=2, sort_keys=True))
