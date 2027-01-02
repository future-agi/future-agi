"""Report or selectively restore Score rows soft-deleted without ``deleted_at``.

By default this command is report-only and writes nothing. Pass
``--apply --label <uuid> [...]`` to restore candidate rows for approved
archived labels only.
"""

from __future__ import annotations

import uuid
from typing import cast

from django.core.management.base import BaseCommand, CommandError
from django.db import IntegrityError, models, transaction
from django.db.models import Count, Max, Min, Q

from model_hub.models.develop_annotations import AnnotationsLabels
from model_hub.models.score import Score
from tracer.models.project import Project
from tracer.services.derived_metrics.pg_response_hooks import (
    cooperative_pg_response_writer,
)


def _active_queue_item_q() -> Q:
    return Q(queue_item__isnull=True) | Q(queue_item__deleted=False)


class Command(BaseCommand):
    help = (
        "Report (default) or selectively restore Score rows soft-deleted "
        "without deleted_at for archived annotation labels."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--apply",
            action="store_true",
            default=False,
            help="Restore candidate scores for the labels passed via --label.",
        )
        parser.add_argument(
            "--label",
            action="append",
            dest="labels",
            default=[],
            help="Approved archived label UUID to restore (repeatable).",
        )

    def handle(self, *args, **options):
        apply_changes: bool = bool(options["apply"])
        raw_labels: list[str] = list(options["labels"] or [])

        if apply_changes and not raw_labels:
            raise CommandError("--apply requires at least one --label <id>.")

        label_ids: list[uuid.UUID] = []
        for raw in raw_labels:
            try:
                label_ids.append(uuid.UUID(str(raw)))
            except ValueError as exc:
                raise CommandError(f"Invalid label UUID: {raw}") from exc

        if not apply_changes:
            self._report()
            return

        self._apply(label_ids)

    def _report(self) -> None:
        base_qs = Score.all_objects.filter(deleted=True, deleted_at__isnull=True)
        grouped = list(
            base_qs.values("label_id")
            .annotate(
                candidates=Count("id", filter=_active_queue_item_q()),
                excluded_queue_item=Count("id", filter=Q(queue_item__deleted=True)),
                min_created_at=Min("created_at", filter=_active_queue_item_q()),
                max_created_at=Max("created_at", filter=_active_queue_item_q()),
            )
            .order_by("label_id")
        )
        if not grouped:
            self.stdout.write("No cascade-deleted score candidates found.")
            return

        ids = [row["label_id"] for row in grouped]
        labels_qs = cast(
            "models.QuerySet[AnnotationsLabels]",
            models.QuerySet(model=AnnotationsLabels),
        )
        labels_by_id = {lbl.pk: lbl for lbl in labels_qs.filter(pk__in=ids)}
        reused_label_ids = set(
            Score.all_objects.filter(label_id__in=ids, deleted=False)
            .values_list("label_id", flat=True)
            .distinct()
        )

        archived_rows = []
        live_rows = []
        for row in grouped:
            lbl = labels_by_id.get(row["label_id"])
            if lbl is None:
                continue
            if lbl.deleted:
                archived_rows.append((lbl, row))
            else:
                live_rows.append((lbl, row))

        self.stdout.write("Archived labels (report-only; pass --apply --label <id>):")
        if not archived_rows:
            self.stdout.write("  (none)")
        for lbl, row in archived_rows:
            reused = lbl.pk in reused_label_ids
            self.stdout.write(
                f"  label={lbl.pk} name={lbl.name!r} "
                f"candidates={row['candidates']} "
                f"excluded_queue_item={row['excluded_queue_item']} "
                f"created_at={row['min_created_at']}..{row['max_created_at']} "
                f"reused={reused}"
            )

        self.stdout.write("Live labels (report-only):")
        if not live_rows:
            self.stdout.write("  (none)")
        for lbl, row in live_rows:
            self.stdout.write(
                f"  label={lbl.pk} name={lbl.name!r} "
                f"candidates={row['candidates']} "
                f"excluded_queue_item={row['excluded_queue_item']} "
                f"created_at={row['min_created_at']}..{row['max_created_at']}"
            )

    def _apply(self, label_ids: list[uuid.UUID]) -> None:
        labels_qs = cast(
            "models.QuerySet[AnnotationsLabels]",
            models.QuerySet(model=AnnotationsLabels),
        )
        labels_by_id = {lbl.pk: lbl for lbl in labels_qs.filter(pk__in=label_ids)}
        for label_id in label_ids:
            lbl = labels_by_id.get(label_id)
            if lbl is None:
                self.stderr.write(f"Skipped label={label_id}: label not found.")
                continue
            if not lbl.deleted:
                self.stderr.write(
                    f"Refused label={label_id}: label is live (report-only)."
                )
                continue
            if Score.all_objects.filter(label_id=label_id, deleted=False).exists():
                self.stderr.write(
                    f"Refused label={label_id}: label is re-used (has live scores)."
                )
                continue

            excluded = Score.all_objects.filter(
                label_id=label_id,
                deleted=True,
                deleted_at__isnull=True,
                queue_item__deleted=True,
            ).count()
            candidates = Score.all_objects.filter(
                _active_queue_item_q(),
                label_id=label_id,
                deleted=True,
                deleted_at__isnull=True,
            )

            restored = 0
            left_deleted: list[uuid.UUID] = []
            with cooperative_pg_response_writer(), transaction.atomic():
                # A deleted project's scores stay deleted. Its deletion takes
                # the same locks, so it comes before this or finds the scores.
                # A score without a project can still have an item that names it.
                named = candidates.filter(tracer_project_id__isnull=False)
                by_item = candidates.filter(
                    tracer_project_id__isnull=True,
                    queue_item__project_id__isnull=False,
                )
                live = list(
                    Project.with_simulation.using("default")
                    .filter(
                        Q(pk__in=named.order_by().values("tracer_project_id"))
                        | Q(pk__in=by_item.order_by().values("queue_item__project_id")),
                        deleted=False,
                    )
                    .order_by("pk")
                    .select_for_update(no_key=True, of=("self",))
                    .values_list("pk", flat=True)
                )
                candidates = candidates.filter(
                    Q(tracer_project_id__in=live)
                    | Q(
                        tracer_project_id__isnull=True,
                        queue_item__project_id__isnull=True,
                    )
                    | Q(tracer_project_id__isnull=True, queue_item__project_id__in=live)
                )
                try:
                    with transaction.atomic():
                        restored = candidates.update(deleted=False, deleted_at=None)
                except IntegrityError:
                    candidate_ids = list(
                        candidates.order_by("created_at", "pk").values_list(
                            "pk", flat=True
                        )
                    )
                    for score_id in candidate_ids:
                        try:
                            with transaction.atomic():
                                restored += Score.all_objects.filter(
                                    pk=score_id
                                ).update(deleted=False, deleted_at=None)
                        except IntegrityError:
                            left_deleted.append(score_id)

            self.stdout.write(
                f"label={label_id} restored={restored} "
                f"excluded_queue_item={excluded} "
                f"left_deleted={len(left_deleted)}"
            )
