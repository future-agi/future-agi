"""
Backfill annotation queue member multi-role data.

Usage:
    python manage.py backfill_annotation_queue_roles
    python manage.py backfill_annotation_queue_roles --dry-run
"""

import structlog
from django.core.management.base import BaseCommand
from django.db import transaction

from model_hub.models.annotation_queues import (
    AnnotationQueue,
    AnnotationQueueAnnotator,
    is_current_queue_scope_member,
    normalize_annotator_roles,
    primary_annotator_role,
)
from model_hub.models.choices import AnnotatorRole

logger = structlog.get_logger(__name__)

CREATOR_FULL_ACCESS_ROLES = [
    AnnotatorRole.MANAGER.value,
    AnnotatorRole.REVIEWER.value,
    AnnotatorRole.ANNOTATOR.value,
]


def merge_roles(*role_groups):
    merged = []
    for group in role_groups:
        for role in normalize_annotator_roles(group, default=None):
            if role not in merged:
                merged.append(role)
    return normalize_annotator_roles(merged, default=None)


class Command(BaseCommand):
    help = (
        "Backfill AnnotationQueueAnnotator.roles from legacy role values and "
        "ensure queue creators have manager, reviewer, and annotator roles."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Print the changes that would be made without writing them.",
        )

    def handle(self, *args, **options):
        dry_run = options["dry_run"]

        with transaction.atomic():
            updated = self._backfill_existing_memberships(dry_run=dry_run)
            created = self._create_missing_creator_memberships(dry_run=dry_run)

            if dry_run:
                transaction.set_rollback(True)

        summary = (
            f"Annotation queue role backfill complete: "
            f"{updated} memberships updated, {created} creator memberships created."
        )
        if dry_run:
            summary = f"DRY RUN: {summary}"
        self.stdout.write(self.style.SUCCESS(summary))

    def _backfill_existing_memberships(self, *, dry_run):
        updated = 0
        memberships = (
            AnnotationQueueAnnotator.all_objects.select_related(
                "queue",
                "queue__organization",
                "queue__workspace",
                "user",
            )
            .filter(queue__isnull=False, user__isnull=False)
            .iterator()
        )

        for membership in memberships:
            stored_roles = normalize_annotator_roles(
                membership.roles,
                default=None,
            )
            roles = stored_roles or normalize_annotator_roles(membership.role)
            if (
                membership.queue_id
                and membership.user_id
                and membership.queue.created_by_id == membership.user_id
            ):
                if is_current_queue_scope_member(membership.queue, membership.user):
                    roles = merge_roles(roles, CREATOR_FULL_ACCESS_ROLES)
                else:
                    logger.debug(
                        "annotation_queue_creator_backfill_upgrade_skipped_non_member",
                        queue_id=str(membership.queue_id),
                        user_id=str(membership.user_id),
                    )

            primary_role = primary_annotator_role(roles)
            if membership.role == primary_role and stored_roles == roles:
                continue

            updated += 1
            if dry_run:
                continue
            membership.role = primary_role
            membership.roles = roles
            membership.save(update_fields=["role", "roles", "updated_at"])

        return updated

    def _create_missing_creator_memberships(self, *, dry_run):
        created = 0
        queues = (
            AnnotationQueue.objects.filter(created_by__isnull=False)
            .select_related("created_by", "organization", "workspace")
            .iterator()
        )

        for queue in queues:
            if not is_current_queue_scope_member(queue, queue.created_by):
                logger.debug(
                    "annotation_queue_creator_backfill_skipped_non_member",
                    queue_id=str(queue.id),
                    user_id=str(queue.created_by_id),
                )
                continue

            exists = AnnotationQueueAnnotator.objects.filter(
                queue=queue,
                user_id=queue.created_by_id,
                deleted=False,
            ).exists()
            if exists:
                continue

            created += 1
            if dry_run:
                continue
            AnnotationQueueAnnotator.objects.create(
                queue=queue,
                user_id=queue.created_by_id,
                role=AnnotatorRole.MANAGER.value,
                roles=CREATOR_FULL_ACCESS_ROLES,
            )

        return created
