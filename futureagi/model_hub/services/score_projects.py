"""Serialize score writes with deletion of their tracer projects."""

from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from typing import Any

from django.db import router, transaction

from model_hub.models.annotation_queues import QueueItem
from model_hub.models.score import Score
from model_hub.utils.annotation_queue_helpers import project_accessible_in_scope
from tfc.routers import force_primary
from tracer.models.project import Project
from tracer.services.derived_metrics.pg_response_hooks import (
    cooperative_pg_response_writer,
)


@contextmanager
def score_project_write(
    source_type: str,
    project_ids: Iterable[Any],
    organization_id: Any,
    *,
    workspace: Any = None,
    item: QueueItem | None = None,
) -> Iterator[str | None]:
    """Yield the score write alias, or None if a source is no longer available.

    Resolve sources before entering. Deletion takes the gate and the same
    project locks in primary key order. Hold them through item attachment and
    the score write, even when a cached locator supplied the project id.
    """
    using = router.db_for_write(Score)
    ids = {str(pk) for pk in project_ids if pk}
    with (
        cooperative_pg_response_writer(using=using),
        transaction.atomic(using=using),
        force_primary(),
    ):
        if not ids:
            # No project is known, as for an item from before items recorded
            # one. The score names none either, so no deletion can miss it.
            yield using
            return

        projects = list(
            # A simulation project is hidden from lists, not unavailable.
            Project.with_simulation.using(using)
            .filter(pk__in=ids, organization_id=organization_id, deleted=False)
            .select_related("workspace")
            .only("id", "organization_id", "deleted", "workspace__is_default")
            .order_by("pk")
            .select_for_update(no_key=True, of=("self",))
        )
        if len(projects) != len(ids) or not all(
            project_accessible_in_scope(
                project, organization_id=organization_id, workspace=workspace
            )
            for project in projects
        ):
            yield None
            return

        if item is not None:
            # Check the item's own scope too. A request can span workspaces.
            if len(projects) != 1 or not project_accessible_in_scope(
                projects[0],
                organization_id=item.organization_id,
                workspace=item.workspace,
            ):
                yield None
                return
        yield using
