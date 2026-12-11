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


def reference_allowed(owner_graph: Graph | None, ref_graph: Graph | None) -> bool:
    """Return whether a subgraph node in ``owner_graph`` may use ``ref_graph``.

    This is the per-object form of ``reference_versions`` and must agree with
    it. A template graph is always allowed. Any other graph needs the owner's
    organization and the owner's workspace, where no workspace only matches
    no workspace. An owner without an organization may use templates only,
    and a deleted graph is never allowed.
    """
    if owner_graph is None or ref_graph is None or ref_graph.deleted:
        return False
    if ref_graph.is_template:
        return True
    if owner_graph.organization_id is None:
        return False
    return bool(
        ref_graph.organization_id == owner_graph.organization_id
        and ref_graph.workspace_id == owner_graph.workspace_id
    )


def node_reference_unusable(node) -> bool:
    """Return whether ``node`` links to a graph version its graph may not use.

    A node without a link returns False. Responses use this to decide whether
    details taken from the linked graph may be shown.
    """
    if node is None or node.ref_graph_version_id is None:
        return False
    ref_version = node.ref_graph_version
    if ref_version is None:
        return True
    return not reference_allowed(node.graph_version.graph, ref_version.graph)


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
