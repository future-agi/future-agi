from django.core.exceptions import ValidationError
from django.db.models import Q, QuerySet

from agent_playground.models.graph import Graph
from agent_playground.models.graph_version import GraphVersion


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


def lock_reference_graphs(owner, version_ids):
    """Lock the owner and all live target graphs in bulk-delete order, inside atomic()."""
    version_ids = set(version_ids)
    targets = reference_versions(owner.organization_id, owner.workspace_id).filter(
        pk__in=version_ids
    )
    graph_ids = list(targets.values_list("graph_id", flat=True))
    if len(graph_ids) != len(version_ids):
        raise ValidationError("Referenced graph version not found")

    required = {owner.pk, *graph_ids}
    locked = set(
        Graph.no_workspace_objects.using("default")
        .filter(pk__in=required)
        .order_by("pk")
        .select_for_update()
        .values_list("pk", flat=True)
    )
    if owner.pk not in locked:
        raise Graph.DoesNotExist
    # A version (but not its parent) may have been deleted while we waited.
    live_count = targets.filter(graph_id__in=locked).count()
    if locked != required or live_count != len(version_ids):
        raise ValidationError("Referenced graph version not found")
