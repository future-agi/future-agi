"""Attach orphan ``Score`` rows (``queue_item IS NULL``) to a default queue.

Pre-revamp, many code paths wrote Score with no ``queue_item`` attribution
(legacy span-annotation endpoint, agent tools, inline ``/scores/`` writes
before the queue resolver landed). Under the new per-queue uniqueness
contract those rows are invisible in every queue's drawer/history/export —
the read path strictly filters by ``queue_item == this item``.

This command iterates orphans grouped by source, resolves the default
queue for the source's scope (creating one if missing), gets-or-creates
a ``QueueItem`` on that queue for the source, and updates each orphan's
``queue_item_id`` to point at it. Source-level scope (project / dataset /
agent_definition) is the same resolution the live write paths use via
``resolve_default_queue_item_for_source``.

Safe to run repeatedly: the filter ``queue_item__isnull=True`` makes
the work idempotent — re-running finds nothing.

Collision policy: if a per-queue Score already occupies the destination
key ``(source, label, annotator, default_item)``, the orphan is
soft-deleted (the per-queue row is newer / more authoritative).
"""

from collections import defaultdict

from django.core.management.base import BaseCommand
from django.db import transaction
from django.db.utils import IntegrityError
from django.utils import timezone

from model_hub.models.annotation_queues import AnnotationQueue
from model_hub.models.score import SCORE_SOURCE_FK_MAP, Score
from model_hub.utils.annotation_queue_helpers import (
    DefaultQueueArchived,
    _get_source_organization,
    _resolve_default_queue_scope,
    resolve_default_queue_item_for_source,
    resolve_source_organization_and_workspace,
)


def _workspace_matches_target(score_workspace, target_workspace) -> bool:
    """Return True when a score's workspace matches the target queue's workspace."""
    if score_workspace is None or target_workspace is None:
        if score_workspace is None and target_workspace is None:
            return True
        ws = score_workspace or target_workspace
        return bool(getattr(ws, "is_default", False))
    if score_workspace.pk == target_workspace.pk:
        return True
    return bool(
        getattr(score_workspace, "is_default", False)
        and getattr(target_workspace, "is_default", False)
        and score_workspace.organization_id == target_workspace.organization_id
    )


class Command(BaseCommand):
    help = "Attach orphan Score rows to the default queue's item for their source."

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Report counts without writing.",
        )
        parser.add_argument(
            "--batch-size",
            type=int,
            default=500,
            help="Number of orphans to process per transaction (default 500).",
        )

    def handle(self, *args, **options):
        dry_run = options["dry_run"]
        batch_size = options["batch_size"]

        orphan_qs = Score.objects.filter(
            queue_item__isnull=True, deleted=False
        ).select_related(
            "trace",
            "observation_span",
            "trace_session",
            "call_execution",
            "prototype_run",
            "dataset_row",
            "annotator",
            "organization",
            "workspace",
        )

        total = orphan_qs.count()
        self.stdout.write(self.style.NOTICE(f"Found {total} orphan Score rows."))
        if total == 0:
            return

        # Group orphans by (source_type, source_id) so we resolve the
        # queue + queue_item once per group instead of per-row.
        by_source = defaultdict(list)
        for score in orphan_qs.iterator(chunk_size=batch_size):
            fk_field = SCORE_SOURCE_FK_MAP.get(score.source_type)
            if not fk_field:
                continue
            source_id = getattr(score, f"{fk_field}_id", None)
            if not source_id:
                continue
            by_source[(score.source_type, str(source_id))].append(score)

        stats = {
            "attached": 0,
            "skipped_no_scope": 0,
            "skipped_archived": 0,
            "skipped_org_mismatch": 0,
            "skipped_workspace_mismatch": 0,
            "skipped_conflict": 0,
            "soft_deleted_collision": 0,
            "queues_created_or_reused": 0,
            "items_created_or_reused": 0,
        }

        for (source_type, _source_id), scores in by_source.items():
            sample = scores[0]
            fk_field = SCORE_SOURCE_FK_MAP[source_type]
            source_obj = getattr(sample, fk_field, None)
            if source_obj is None:
                stats["skipped_no_scope"] += len(scores)
                continue

            source_org = _get_source_organization(source_obj)
            if source_org is None:
                stats["skipped_no_scope"] += len(scores)
                continue

            matching_scores: list[Score] = []
            for score in scores:
                if score.organization_id == source_org.pk:
                    matching_scores.append(score)
                else:
                    stats["skipped_org_mismatch"] += 1
                    self.stdout.write(f"  Skipped org-mismatch score {score.id}")
            if not matching_scores:
                continue

            lookup, _scope_name = _resolve_default_queue_scope(
                source_type, source_obj, organization=source_org
            )
            if not lookup:
                stats["skipped_no_scope"] += len(matching_scores)
                continue

            existing_queue = (
                AnnotationQueue.no_workspace_objects.filter(
                    **lookup,
                    is_default=True,
                    deleted=False,
                    organization=source_org,
                )
                .select_related("workspace")
                .first()
            )
            if existing_queue is None:
                existing_queue = (
                    AnnotationQueue.all_objects.filter(
                        **lookup,
                        is_default=True,
                        deleted=True,
                        organization=source_org,
                    )
                    .select_related("workspace")
                    .order_by("-deleted_at")
                    .first()
                )
            if existing_queue is not None:
                target_workspace = existing_queue.workspace
            else:
                scope_obj = next(iter(lookup.values()))
                target_workspace = getattr(scope_obj, "workspace", None)
                if (
                    target_workspace is not None
                    and getattr(target_workspace, "organization_id", None)
                    != source_org.pk
                ):
                    target_workspace = None
                if target_workspace is None:
                    _, source_ws = resolve_source_organization_and_workspace(
                        source_type, source_obj, organization=source_org
                    )
                    if (
                        source_ws is not None
                        and getattr(source_ws, "organization_id", None) == source_org.pk
                    ):
                        target_workspace = source_ws

            eligible_scores: list[Score] = []
            for score in matching_scores:
                if _workspace_matches_target(score.workspace, target_workspace):
                    eligible_scores.append(score)
                else:
                    stats["skipped_workspace_mismatch"] += 1
                    self.stdout.write(f"  Skipped workspace-mismatch score {score.id}")
            if not eligible_scores:
                continue

            sample = eligible_scores[0]

            # Use the first score's annotator as the "creator" for any
            # auto-created queue. The queue is shared across annotators
            # anyway — created_by is only meta.
            creator = sample.annotator or None
            if creator is None:
                # SpanNotes/agent-auto can be annotator-less; fall back to
                # one of the org's members via the organization owner.
                creator = source_org.owner if hasattr(source_org, "owner") else None
            if creator is None:
                stats["skipped_no_scope"] += len(eligible_scores)
                continue

            group_attached = 0
            group_soft_deleted = 0
            group_no_scope = 0
            group_items = 0
            try:
                with transaction.atomic():
                    queue_item = resolve_default_queue_item_for_source(
                        source_type,
                        source_obj,
                        source_org,
                        creator,
                    )
                    if queue_item is None:
                        group_no_scope = len(eligible_scores)
                        if dry_run:
                            transaction.set_rollback(True)
                    else:
                        group_items = 1
                        for score in eligible_scores:
                            # Detect collisions up-front so dry-run reports
                            # accurately and the real run avoids round-tripping
                            # an IntegrityError.
                            fk_lookup = {
                                f"{fk_field}_id": getattr(score, f"{fk_field}_id")
                            }
                            collision = (
                                Score.objects.filter(
                                    **fk_lookup,
                                    label=score.label,
                                    annotator=score.annotator,
                                    queue_item=queue_item,
                                    deleted=False,
                                )
                                .exclude(pk=score.pk)
                                .exists()
                            )
                            if dry_run:
                                if collision:
                                    group_soft_deleted += 1
                                else:
                                    group_attached += 1
                                continue
                            if collision:
                                score.queue_item = None
                                score.deleted = True
                                score.deleted_at = timezone.now()
                                score.save(
                                    update_fields=[
                                        "queue_item",
                                        "deleted",
                                        "deleted_at",
                                        "updated_at",
                                    ]
                                )
                                group_soft_deleted += 1
                            else:
                                score.queue_item = queue_item
                                score.save(update_fields=["queue_item", "updated_at"])
                                group_attached += 1

                        if dry_run:
                            transaction.set_rollback(True)
            except DefaultQueueArchived:
                stats["skipped_archived"] += len(eligible_scores)
                continue
            except IntegrityError:
                stats["skipped_conflict"] += len(eligible_scores)
                conflicting_ids = list(
                    AnnotationQueue.no_workspace_objects.filter(
                        **lookup,
                        is_default=True,
                        deleted=False,
                    )
                    .exclude(organization=source_org)
                    .values_list("id", flat=True)
                )
                if conflicting_ids:
                    ids_str = ", ".join(str(qid) for qid in conflicting_ids)
                    self.stdout.write(
                        self.style.WARNING(
                            f"  Skipped conflicting default queue(s): {ids_str}"
                        )
                    )
                else:
                    self.stdout.write(
                        self.style.WARNING(
                            f"  Skipped conflicting default queue for "
                            f"{source_type} {_source_id}"
                        )
                    )
                continue

            stats["attached"] += group_attached
            stats["soft_deleted_collision"] += group_soft_deleted
            stats["skipped_no_scope"] += group_no_scope
            stats["items_created_or_reused"] += group_items

        self.stdout.write("")
        prefix = "[DRY RUN] " if dry_run else ""
        self.stdout.write(self.style.SUCCESS(f"{prefix}Score backfill summary"))
        self.stdout.write(f"  Total orphans:                   {total}")
        self.stdout.write(f"  Attached to default queue item:  {stats['attached']}")
        self.stdout.write(
            f"  Skipped (no resolvable scope):   {stats['skipped_no_scope']}"
        )
        self.stdout.write(
            f"  Skipped (default queue archived): {stats['skipped_archived']}"
        )
        self.stdout.write(
            f"  Skipped (org mismatch):          {stats['skipped_org_mismatch']}"
        )
        self.stdout.write(
            f"  Skipped (workspace mismatch):    {stats['skipped_workspace_mismatch']}"
        )
        self.stdout.write(
            f"  Skipped (conflict):              {stats['skipped_conflict']}"
        )
        self.stdout.write(
            f"  Soft-deleted (collision):        {stats['soft_deleted_collision']}"
        )
        self.stdout.write(
            f"  Queue items created or reused:   {stats['items_created_or_reused']}"
        )
