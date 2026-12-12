from typing import Any

from django.core.exceptions import ValidationError
from django.db.models import Q, QuerySet

from agent_playground.models.graph import Graph
from agent_playground.models.graph_version import GraphVersion

_UNSET: Any = object()


def reference_versions(organization_id, workspace_id) -> QuerySet[GraphVersion]:
    # Templates are shared. An unresolved workspace must not widen private scope.
    scope = Q(graph__is_template=True)
    if organization_id is not None:
        scope |= Q(
            graph__organization_id=organization_id, graph__workspace_id=workspace_id
        )
    return GraphVersion.no_workspace_objects.using("default").filter(
        scope, graph__deleted=False
    )


def lock_reference_graphs(
    owner,
    version_ids,
    *,
    owner_version_id=None,
    organization_id=_UNSET,
    workspace_id=_UNSET,
    allow_template_owner: bool = True,
):
    """Lock the owner and all live target graphs in bulk-delete order, inside atomic()."""
    expected_org_id = (
        owner.organization_id if organization_id is _UNSET else organization_id
    )
    expected_ws_id = owner.workspace_id if workspace_id is _UNSET else workspace_id
    if (
        owner.organization_id != expected_org_id
        or owner.workspace_id != expected_ws_id
        or (not allow_template_owner and owner.is_template)
    ):
        raise Graph.DoesNotExist

    version_ids = set(version_ids)
    targets = reference_versions(expected_org_id, expected_ws_id).filter(
        pk__in=version_ids
    )
    if version_ids:
        graph_ids = list(targets.values_list("graph_id", flat=True))
        if len(graph_ids) != len(version_ids):
            raise ValidationError("Referenced graph version not found")
    else:
        graph_ids = []

    required = {owner.pk, *graph_ids}
    locked_rows = {
        pk: (org_id, ws_id, is_template)
        for pk, org_id, ws_id, is_template in (
            Graph.no_workspace_objects.using("default")
            .filter(pk__in=required)
            .order_by("pk")
            .select_for_update()
            .values_list("pk", "organization_id", "workspace_id", "is_template")
        )
    }
    owner_state = locked_rows.get(owner.pk)
    if owner_state is None or owner_state != (
        expected_org_id,
        expected_ws_id,
        owner.is_template,
    ):
        raise Graph.DoesNotExist

    if owner_version_id is not None:
        owner_versions = GraphVersion.no_workspace_objects.using("default")
        if (
            owner_versions.filter(pk=owner_version_id, graph_id=owner.pk)
            .select_for_update()
            .values_list("pk", flat=True)
            .first()
            is None
        ):
            raise GraphVersion.DoesNotExist

    locked = set(locked_rows)
    if version_ids:
        # A version (but not its parent) may have been deleted while we waited.
        live_count = targets.filter(graph_id__in=locked).count()
        if locked != required or live_count != len(version_ids):
            raise ValidationError("Referenced graph version not found")
