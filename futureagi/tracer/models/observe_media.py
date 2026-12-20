"""Media offloaded from span input/output at ingest.

A base64 data URI above the size threshold is stored once per
``(project, sha256, mime type)`` in object storage; spans keep a reference token that
names the row below. Rows are soft-deleted; a project hard delete removes them
outright.
"""

import uuid

import structlog
from django.db import models, transaction
from django.db.models.signals import post_delete, post_save
from django.dispatch import receiver

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from tfc.utils.base_model import BaseModel
from tracer.models.project import Project

logger = structlog.get_logger(__name__)


class ObserveMedia(BaseModel):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    organization = models.ForeignKey(
        Organization, on_delete=models.CASCADE, related_name="observe_media"
    )
    workspace = models.ForeignKey(
        Workspace,
        on_delete=models.CASCADE,
        related_name="observe_media",
        null=True,
        blank=True,
    )
    project = models.ForeignKey(
        Project, on_delete=models.CASCADE, related_name="observe_media"
    )
    sha256 = models.CharField(max_length=64)
    mime_type = models.CharField(max_length=127)
    size_bytes = models.BigIntegerField()
    storage_key = models.CharField(max_length=512)

    class Meta:
        db_table = "tracer_observe_media"
        ordering = ["created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["project", "sha256", "mime_type"],
                condition=models.Q(deleted=False),
                name="observe_media_project_sha_uniq",
            ),
        ]

    def delete(self, using=None, keep_parents=False):
        """Soft delete; the stored object is removed after the commit."""
        from tracer.utils.media_offload import remove_media_objects_after_commit

        super().delete(using=using, keep_parents=keep_parents)
        remove_media_objects_after_commit([self.storage_key])

    def __str__(self):
        return f"ObserveMedia {self.id} {self.mime_type} {self.size_bytes}B"


@receiver(post_delete, sender=ObserveMedia)
def _remove_object_of_a_deleted_row(sender, instance, **kwargs):
    """Rows removed outright (a queryset delete, a project hard delete) take
    their stored object with them, after the commit. A soft-deleted row is
    included: its earlier best-effort removal may have failed. The removal skips
    a key a live row uses again (the same content ingested again), and removing
    an object already gone is a no-op."""
    from tracer.utils.media_offload import remove_media_objects_after_commit

    remove_media_objects_after_commit([instance.storage_key])


@receiver(post_save, sender=Project)
def _purge_media_of_a_redacting_project(sender, instance, **kwargs):
    """A project that redacts PII (any mode) keeps no stored media: the purge is
    enqueued after the commit. Saves of non-redacting projects cost nothing; an
    enqueue failure is logged and never fails the save."""
    from tracer.utils.media_offload import project_redacts_pii

    if not project_redacts_pii(instance):
        return
    if not ObserveMedia.all_objects.filter(
        project_id=instance.pk, deleted=False
    ).exists():
        return
    project_id = str(instance.pk)

    def enqueue():
        from tracer.tasks.media_purge import purge_observe_media

        try:
            purge_observe_media.delay(project_id)
        except Exception as exc:  # noqa: BLE001 - best-effort async purge enqueue on commit; never fail model save
            logger.warning(
                "media_purge_enqueue_failed",
                project_id=project_id,
                error_class=type(exc).__name__,
            )

    transaction.on_commit(enqueue)
