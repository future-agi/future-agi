"""Shared archive rule for annotation labels across Labels page and Observe drawer."""

from typing import cast

from django.db import models, transaction

from model_hub.models.develop_annotations import Annotations, AnnotationsLabels
from tracer.services.derived_metrics.pg_response_hooks import (
    cooperative_pg_response_writer,
)


class LabelInUseError(Exception):
    """Raised when a label is still attached to active annotation tasks."""


def archive_label(label: AnnotationsLabels, *, refuse_if_in_use: bool = False) -> None:
    """Soft-delete ``label`` without deleting its scores.

    Enters ``cooperative_pg_response_writer()`` before locking the label row so
    the lock order matches batch score writes (writer -> label row). Locks via
    an unscoped ``QuerySet`` so request workspace/org middleware cannot hide
    the row, and calls ``delete()`` on the locked row rather than the caller's
    potentially stale instance.
    """
    with cooperative_pg_response_writer(), transaction.atomic():
        locked = (
            cast(
                "models.QuerySet[AnnotationsLabels]",
                models.QuerySet(model=AnnotationsLabels),
            )
            .filter(pk=label.pk, organization_id=label.organization_id)
            .select_for_update(of=("self",), no_key=True)
            .first()
        )
        if locked is None:
            raise AnnotationsLabels.DoesNotExist
        if (
            refuse_if_in_use
            and Annotations.objects.filter(labels=label.pk, deleted=False).exists()
        ):
            raise LabelInUseError(
                "Cannot delete label: it is in use by active annotation tasks"
            )
        locked.delete()
