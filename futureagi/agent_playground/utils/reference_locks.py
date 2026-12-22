from typing import Any

from django.core.exceptions import ValidationError
from django.db import DatabaseError
from django.db.models import Q, QuerySet

from agent_playground.models.graph import Graph
from agent_playground.models.graph_version import GraphVersion

# Answers of the reference checks made while building one response, keyed by
# owner graph id and linked version id.
ReferenceChecks = dict[tuple, bool]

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


def version_reference_allowed(
    owner_graph: Graph | None, ref_version: GraphVersion | None
) -> bool:
    """Return whether ``owner_graph`` may use the graph version ``ref_version``.

    The version form of ``reference_allowed``; it too must agree with
    ``reference_versions``. A missing or deleted version is never allowed, and
    otherwise the version's graph decides.
    """
    if ref_version is None or ref_version.deleted:
        return False
    return reference_allowed(owner_graph, ref_version.graph)


def node_reference_unusable(node, checks: ReferenceChecks | None = None) -> bool:
    """Return whether ``node`` links to a graph version its graph may not use.

    The direct link and every link nested inside the linked version are
    checked, as activation does (see ``can_reference_graph_version``). A node
    without a link returns False. Responses use this to decide whether
    details taken from the linked graph may be shown.

    ``checks`` keeps the answers of one response, keyed by owner graph and
    linked version, so each linked version is walked once.
    """
    if node is None or node.ref_graph_version_id is None:
        return False
    ref_version = node.ref_graph_version
    if ref_version is None:
        return True
    return _version_unusable(node.graph_version, ref_version, checks)


def _version_unusable(
    graph_version, ref_version, checks: ReferenceChecks | None
) -> bool:
    """Return whether the graph of ``graph_version`` may not use
    ``ref_version`` and every link nested inside it.

    A missing version is not usable. Answers are kept in ``checks``, keyed by
    owner graph id and version id.
    """
    if ref_version is None:
        return True
    key = (graph_version.graph_id, ref_version.id)
    if checks is not None and key in checks:
        return checks[key]
    from agent_playground.utils import graph_validation

    allowed = graph_validation.can_reference_graph_version(
        graph_version.graph, ref_version
    )
    if checks is not None:
        checks[key] = not allowed
    return not allowed


def port_reference_unusable(port, checks: ReferenceChecks | None = None) -> bool:
    """Return whether ``port`` mirrors a graph its node's graph may not use.

    That holds when its node's link may not be used (see
    ``node_reference_unusable``). A port left from an earlier link, whose
    linked port sits outside the version its node links to now, is judged by
    that earlier version: it is shown when the node's graph may still use
    that version and everything nested in it, and blanked otherwise. A
    deleted or missing linked port counts as not usable there.
    """
    if port is None:
        return False
    node = port.node
    if node_reference_unusable(node, checks):
        return True
    if port.ref_port_id is None:
        return False
    ref_port = port.ref_port
    if ref_port is None:
        return True
    ref_version_id = ref_port.node.graph_version_id
    if ref_version_id == node.ref_graph_version_id:
        return False
    if ref_port.deleted:
        return True
    earlier_version = ref_port.node.graph_version
    return _version_unusable(node.graph_version, earlier_version, checks)


def version_links_usable(graph_version_id) -> bool:
    """Return whether every subgraph link of a graph version may be used.

    Each live node of the version that links a version is judged by
    ``node_reference_unusable``: the graph holding it must be allowed to use
    the linked version and every link nested inside it, as activation
    requires, and a missing or deleted linked version may not be used. A run
    checks this when it starts, since links may change after activation.
    """
    from agent_playground.models.node import Node

    links = Node.no_workspace_objects.filter(
        graph_version_id=graph_version_id, ref_graph_version__isnull=False
    ).select_related("graph_version__graph", "ref_graph_version__graph")
    checks: ReferenceChecks = {}
    return not any(node_reference_unusable(link, checks) for link in links)


def lock_reference_graphs(
    owner,
    version_ids,
    *,
    owner_version_id=None,
    organization_id=_UNSET,
    workspace_id=_UNSET,
    allow_template_owner: bool = True,
    include_nested: bool = False,
):
    """Lock the owner and all live target graphs in bulk-delete order, inside atomic().

    Pass ``include_nested=True`` when the same transaction will activate the
    version (for example ``create_version`` with ``status="active"``) so all
    reachable nested referenced graphs are acquired in the same ascending-``pk``
    lock pass before any graph lock is held.
    """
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

    direct_required = {owner.pk, *graph_ids}
    nested_graph_ids = (
        _reachable_graph_ids_from_versions(expected_org_id, expected_ws_id, version_ids)
        if include_nested and version_ids
        else set()
    )
    required = direct_required | nested_graph_ids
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
        if not direct_required.issubset(locked) or live_count != len(version_ids):
            raise ValidationError("Referenced graph version not found")

    if include_nested and version_ids:
        extra_ids = (
            _reachable_graph_ids_from_versions(
                expected_org_id, expected_ws_id, version_ids
            )
            - locked
        )
        if extra_ids:
            try:
                list(
                    Graph.no_workspace_objects.using("default")
                    .filter(pk__in=extra_ids)
                    .order_by("pk")
                    .select_for_update(nowait=True)
                    .values_list("pk", flat=True)
                )
            except DatabaseError as exc:
                raise ValidationError(
                    "Referenced graphs changed concurrently; please retry activation"
                ) from exc


def _reachable_graph_ids_from_versions(
    organization_id, workspace_id, seed_version_ids
) -> set:
    """Collect in-scope graph IDs reachable via subgraph nodes from ``seed_version_ids``."""
    from agent_playground.models.node import Node
    from agent_playground.utils.graph_validation import MAX_REFERENCE_DEPTH

    frontier = list(dict.fromkeys(seed_version_ids))
    if not frontier:
        return set()

    scope = Q(ref_graph_version__graph__is_template=True)
    if organization_id is not None:
        scope |= Q(
            ref_graph_version__graph__organization_id=organization_id,
            ref_graph_version__graph__workspace_id=workspace_id,
        )

    graph_ids: set = set()
    visited_versions = set(frontier)
    for _ in range(MAX_REFERENCE_DEPTH):
        if not frontier:
            break
        rows = (
            Node.no_workspace_objects.using("default")
            .filter(
                scope,
                graph_version_id__in=frontier,
                ref_graph_version__isnull=False,
                ref_graph_version__graph__deleted=False,
            )
            .values_list("ref_graph_version_id", "ref_graph_version__graph_id")
        )
        next_frontier = []
        for ref_vid, ref_gid in rows:
            if ref_gid is not None:
                graph_ids.add(ref_gid)
            if ref_vid not in visited_versions:
                visited_versions.add(ref_vid)
                next_frontier.append(ref_vid)
        frontier = next_frontier
    return graph_ids


def _reachable_reference_graph_ids(owner: Graph, version_id) -> set:
    """Collect in-scope graph IDs for direct and nested links of ``version_id``."""
    if (
        not GraphVersion.no_workspace_objects.using("default")
        .filter(pk=version_id, graph_id=owner.pk)
        .exists()
    ):
        return set()

    return _reachable_graph_ids_from_versions(
        owner.organization_id, owner.workspace_id, [version_id]
    )


def lock_activation_graphs(owner: Graph, version_id) -> tuple[Graph, GraphVersion]:
    """Lock owner, reachable in-scope referenced graphs, and version safely.

    Acquires ``Graph`` row locks in ascending ``pk`` order (matching ``bulk_delete``
    and ``lock_reference_graphs``) before locking ``GraphVersion`` so activation
    validation runs with every in-scope referenced graph held. Callers that
    already hold ``Graph`` row locks in the same transaction must acquire the
    owner and all reachable nested referenced graphs up front in ascending ``pk``
    order (see ``lock_reference_graphs(..., include_nested=True)``) so this call
    never acquires an additional blocking lock out of order.
    """
    expected_state = (owner.organization_id, owner.workspace_id, owner.is_template)
    ref_graph_ids = _reachable_reference_graph_ids(owner, version_id)
    required = {owner.pk, *ref_graph_ids}
    locked_graphs = {
        g.pk: g
        for g in (
            Graph.no_workspace_objects.using("default")
            .filter(pk__in=required)
            .order_by("pk")
            .select_for_update()
        )
    }
    locked_graph = locked_graphs.get(owner.pk)
    if (
        locked_graph is None
        or (
            locked_graph.organization_id,
            locked_graph.workspace_id,
            locked_graph.is_template,
        )
        != expected_state
    ):
        raise Graph.DoesNotExist

    extra_ids = _reachable_reference_graph_ids(locked_graph, version_id) - set(
        locked_graphs
    )
    if extra_ids:
        try:
            list(
                Graph.no_workspace_objects.using("default")
                .filter(pk__in=extra_ids)
                .order_by("pk")
                .select_for_update(nowait=True)
                .values_list("pk", flat=True)
            )
        except DatabaseError as exc:
            raise ValidationError(
                "Referenced graphs changed concurrently; please retry activation"
            ) from exc

    locked_version = (
        GraphVersion.no_workspace_objects.using("default")
        .select_for_update()
        .get(pk=version_id, graph_id=locked_graph.pk)
    )

    return locked_graph, locked_version
