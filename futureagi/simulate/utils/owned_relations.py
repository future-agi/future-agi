"""Ownership predicates for simulation relations, applied before hydration.

A nullable run relation is not authority for its target. Graphs have their own
organization and inherit workspace from their scenario. Callers supply an
already-authorized organization/workspace, never a tenant inferred from a graph.

Workspaces follow the managers' rule (``tfc.utils.tenant_scope.workspace_scope_q``):
rows with no workspace predate workspaces and belong with the organization's
default workspace, so the two read each other. An organization has at most one
default workspace (``unique_default_workspace_per_org``); no other workspace
widens, and a missing workspace is never a wildcard.
"""

from copy import copy

from django.db.models import Exists, F, FilteredRelation, OuterRef, Q, Subquery

from accounts.models.workspace import Workspace
from simulate.models import CallExecution, Scenarios
from simulate.models.scenario_graph import ScenarioGraph

_RUN_RELATIONS = frozenset({"agent_definition", "simulator_agent"})


def organization_default_workspace_id(organization_id):
    """The organization's default workspace id, or None."""
    if organization_id is None:
        return None
    return (
        Workspace._base_manager.filter(organization_id=organization_id, is_default=True)
        .values_list("pk", flat=True)
        .first()
    )


def workspace_admits(workspace_id, target_workspace_id, *, organization_id, cache):
    """Whether a reader in ``workspace_id`` reads a row in ``target_workspace_id``.

    The same workspace always matches, with no query. Otherwise a missing
    workspace on either side stands for the organization's default workspace,
    never for every workspace. ``cache`` keeps each organization's default id.
    """
    if workspace_id == target_workspace_id:
        return True
    if organization_id not in cache:
        cache[organization_id] = organization_default_workspace_id(organization_id)
    default_id = cache[organization_id]
    if default_id is None:
        return False
    reader = default_id if workspace_id is None else workspace_id
    target = default_id if target_workspace_id is None else target_workspace_id
    return reader == target


def workspace_rule_q(field, workspace_id, *, organization_id):
    """Queryset form of :func:`workspace_admits` for a workspace id ``field``.

    The organization's default workspace is read inside the same query.
    """
    default_ids = Workspace._base_manager.filter(
        organization_id=organization_id, is_default=True
    ).values("pk")
    missing = Q(**{f"{field}__isnull": True})
    if workspace_id is None:
        return missing | Q(**{f"{field}__in": default_ids})
    return Q(**{field: workspace_id}) | (
        missing & Q(Exists(default_ids.filter(pk=workspace_id)))
    )


def with_owned_run_relation(
    queryset, relation, *, fields=None, default_workspace_id=None
):
    """LEFT JOIN an owned nullable target in the same query as its run.

    Runs with a workspace require that exact workspace; legacy workspace-less
    runs still require organization equality. A run in the organization's
    default workspace, passed as ``default_workspace_id`` because a join
    condition cannot read the workspace table, also owns a legacy target with
    no workspace. A foreign target becomes NULL, not an absent run. Historical
    soft-deleted local targets retain their old read semantics. ``fields``
    projects list-card scalars without hydrating the target or selecting its
    large/private fields (and permits root ``only``).
    """
    if relation not in _RUN_RELATIONS:
        raise ValueError("Unsupported run relation")
    alias = f"_owned_{relation}"
    workspace_match = Q(workspace_id__isnull=True) | Q(
        **{f"{relation}__workspace_id": F("workspace_id")}
    )
    if default_workspace_id is not None:
        workspace_match |= Q(workspace_id=default_workspace_id) & Q(
            **{f"{relation}__workspace_id__isnull": True}
        )
    queryset = queryset.annotate(
        **{
            alias: FilteredRelation(
                relation,
                condition=(
                    Q(**{f"{relation}__organization_id": F("organization_id")})
                    & workspace_match
                ),
            )
        }
    )
    if fields is not None:
        return queryset.annotate(
            **{f"{alias}_{field}": F(f"{alias}__{field}") for field in fields}
        )
    return queryset.select_related(alias)


def owned_run_for_serialization(run, *relations):
    """Use safe joined targets on a copy, including their raw PK fields.

    Never mutate the persisted model's FK/cache during a read. Public query
    builders install the joins above, so serialization issues no relation query.
    Standalone/internal serializers without those joins use one scoped lookup,
    never an unguarded FK traversal, and preserve same-owner historical targets.
    """
    result = copy(run)
    result._state = copy(run._state)
    result._state.fields_cache = run._state.fields_cache.copy()
    for relation in relations:
        if relation not in _RUN_RELATIONS:
            raise ValueError("Unsupported run relation")
        alias = f"_owned_{relation}"
        if hasattr(run, alias):
            related = getattr(run, alias)
        else:
            field = run._meta.get_field(relation)
            related_id = getattr(run, field.attname)
            related = None
            if related_id is not None and run.organization_id is not None:
                query = field.related_model._base_manager.filter(
                    pk=related_id, organization_id=run.organization_id
                )
                if run.workspace_id is not None:
                    query = query.filter(
                        workspace_rule_q(
                            "workspace_id",
                            run.workspace_id,
                            organization_id=run.organization_id,
                        )
                    )
                related = query.first()
        setattr(result, relation, related)
    return result


def owned_scenarios(*, organization_id, workspace_id):
    """Exact caller-tenant scenarios without relying on ambient manager scope.

    The unfiltered base manager retains soft-deleted historical scenarios;
    live-only readers add deleted=False explicitly. Missing organization fails
    closed; a NULL workspace is exact NULL, never a wildcard.
    """
    if organization_id is None:
        return Scenarios._base_manager.none()
    return Scenarios._base_manager.filter(
        organization_id=organization_id, workspace_id=workspace_id
    )


def owned_call_scenario_map(call_ids, *, caller_tenant=None):
    """Project scenario id/name for a batch.

    The call's own run organization is always the ownership floor. Public readers
    must authorize roots first, then supply (organization_id, workspace_id). Their
    default-workspace root guard admits legacy NULL-workspace runs; those runs
    still require the caller's scenario scope here. Without caller scope, a NULL
    run workspace requires a NULL or default-workspace scenario, never a
    wildcard, and a default-workspace run also owns a scenario with no
    workspace. Missing entries are authoritative NULL projections, not
    permission to follow a raw scenario FK. Historical same-tenant scenarios
    remain readable; no FK changes.
    """
    from simulate.services.run_results_v3 import (
        CALL_ROW_METADATA_KEYS,
        CALL_ROW_SCENARIO_FIELDS,
        call_scenario_names,
    )
    from simulate.services.run_results_v3_page import JsonbKeySubset

    if not call_ids:
        return {}
    run_organization = F("test_execution__run_test__organization_id")
    calls = CallExecution._base_manager.filter(
        pk__in=call_ids,
        scenario__organization_id=run_organization,
    )
    legacy_workspace = Q(test_execution__run_test__workspace_id__isnull=True)
    if caller_tenant is not None:
        organization_id, workspace_id = caller_tenant
        if organization_id is None:
            return {}
        calls = calls.filter(
            workspace_rule_q(
                "scenario__workspace_id",
                workspace_id,
                organization_id=organization_id,
            ),
            scenario__organization_id=organization_id,
        )
    else:
        legacy_workspace &= Q(scenario__workspace_id__isnull=True)
    default_run = Q(
        test_execution__run_test__workspace__is_default=True,
        test_execution__run_test__workspace__organization_id=run_organization,
    )
    default_scenario = Q(
        scenario__workspace__is_default=True,
        scenario__workspace__organization_id=run_organization,
    )
    calls = calls.filter(
        Q(scenario__workspace_id=F("test_execution__run_test__workspace_id"))
        | legacy_workspace
        | (Q(scenario__workspace_id__isnull=True) & default_run)
        | (Q(test_execution__run_test__workspace_id__isnull=True) & default_scenario)
    )
    rows = list(
        calls.select_related("scenario")
        .only(
            "test_execution_id",
            *(f"scenario__{field}" for field in CALL_ROW_SCENARIO_FIELDS),
        )
        .annotate(row_metadata=JsonbKeySubset("call_metadata", CALL_ROW_METADATA_KEYS))
    )
    names = call_scenario_names(rows)
    return {
        str(call.pk): {"id": str(call.scenario_id), "name": names[str(call.pk)]}
        for call in rows
    }


def owned_scenario_graphs(*, organization_id, workspace_id):
    """Unhydrated graphs owned by both their scenario and the caller's tenant.

    ``workspace_id=None`` stands for the default workspace, never all
    workspaces, and the default workspace also reads scenarios with no
    workspace. A missing organization fails closed. This deliberately leaves
    active/latest selection to the reader: the scenario task's existing ``get``
    semantics are retained.
    """
    if organization_id is None:
        return ScenarioGraph.objects.none()
    return ScenarioGraph.objects.filter(
        workspace_rule_q(
            "scenario__workspace_id", workspace_id, organization_id=organization_id
        ),
        organization_id=F("scenario__organization_id"),
        scenario__organization_id=organization_id,
        deleted=False,
    )


def owned_scenarios_with_active_graph(*, organization_id, workspace_id):
    """Project graph scalars in the scoped scenario query, not a graph query.

    The detail reader already loads scenarios. Correlated scalar subqueries
    preserve its graph payload without evaluating a ScenarioGraph queryset or
    hydrating graph objects. Apply ownership before newest-active selection,
    exactly as the other readers do; historical local scenarios remain readable.
    """
    graphs = (
        owned_scenario_graphs(
            organization_id=organization_id, workspace_id=workspace_id
        )
        .filter(scenario_id=OuterRef("pk"), is_active=True)
        # Keep the two scalar projections on the same graph when times tie.
        .order_by("-created_at", "-pk")
    )
    return owned_scenarios(
        organization_id=organization_id, workspace_id=workspace_id
    ).annotate(
        _owned_graph_id=Subquery(graphs.values("pk")[:1]),
        _owned_graph_config=Subquery(graphs.values("graph_config")[:1]),
    )


def owned_active_graph_map(scenario_ids, *, organization_id, workspace_id):
    """One filtered query per page, with the newest owned graph per scenario.

    Filter ownership before selecting latest: a newer foreign graph must not
    displace an older owned one. Empty entries are represented by a missing key.
    """
    return {
        str(graph.scenario_id): graph
        for graph in owned_scenario_graphs(
            organization_id=organization_id, workspace_id=workspace_id
        )
        .filter(scenario_id__in=scenario_ids, is_active=True)
        .order_by("scenario_id", "-created_at")
        .distinct("scenario_id")
    }
