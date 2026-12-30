import logging
import operator
from collections import Counter
from collections.abc import Iterable, Sequence
from functools import reduce
from typing import TYPE_CHECKING, Any, TypedDict
from uuid import UUID

from django.contrib.postgres.fields import ArrayField
from django.core.cache import cache
from django.db.models import (
    BooleanField,
    Case,
    CharField,
    Count,
    Exists,
    F,
    Func,
    IntegerField,
    JSONField,
    OuterRef,
    Q,
    QuerySet,
    Subquery,
    TextField,
    UUIDField,
    Value,
    When,
)
from django.db.models.expressions import OrderBy
from django.db.models.fields.json import KT, KeyTransform
from django.db.models.functions import Cast, Coalesce, Lower, NullIf

from simulate.constants.agent_filters import AGENT_SOURCE_VALUES, AGENT_SOURCES_BY_LABEL
from simulate.models import (
    AgentDefinition,
    AgentVersion,
    AgentVersionSetup,
    HarnessAgentVersionRuntime,
    HarnessSuiteMember,
    HostedHarnessJob,
    RunTest,
)
from simulate.selectors.agent_environments import (
    LIST_OWNER,
    LISTED_CLASSES,
    OWNER,
    UNVERSIONED_BUILD,
    deduplicate_environment_rows,
    environment_jobs,
    in_scope,
    listed_environment_jobs,
    listed_under_any,
    listed_under_outer_agent,
    pending_composition_keys,
    unversioned_under_outer_agent,
    with_listing_class,
    with_metadata_agent,
    workspace_scope,
)
from simulate.selectors.runs import user_executions
from simulate.services.harness_environment import (
    _environment_name,
    environment_name,
    run_summaries,
)
from simulate.services.production_project import project_has_traces
from tracer.models.project import Project

if TYPE_CHECKING:
    from django_stubs_ext import WithAnnotations

ENVIRONMENTS_PER_ROW = 5

_ENVIRONMENT_CONDITIONS = {
    "with": Q(_in_environment=True),
    "without": Q(_in_environment=False),
}
_OBSERVE_CONDITIONS = {"linked": Q(_observed=True), "not_linked": Q(_observed=False)}
_FILTER_CONDITIONS = {
    "agent_type": lambda value: Q(agent_type=value),
    "source": lambda value: Q(_source__in=AGENT_SOURCE_VALUES[value]),
    "environments": _ENVIRONMENT_CONDITIONS.__getitem__,
    "observe": _OBSERVE_CONDITIONS.__getitem__,
}


_ENVIRONMENT_REFS_SQL = (
    "(SELECT jsonb_build_array(m ->> 'agent_name', m ->> 'name',"
    " src ->> 'repository', src ->> 'kind')"
    " FROM (SELECT %(expressions)s OFFSET 0) AS refs (m, src))"
)


def _environment_refs() -> Func:
    return Func(
        KeyTransform("metadata", "payload"),
        KeyTransform("source", "payload"),
        template=_ENVIRONMENT_REFS_SQL,
        output_field=JSONField(),
    )


def _exact_workspace(workspace_id: Any) -> Q:
    return (
        Q(workspace__isnull=True)
        if workspace_id is None
        else Q(workspace_id=workspace_id)
    )


class _JobOwner(TypedDict):
    _owner: Any


def _environment_jobs(
    workspace: Any,
) -> "QuerySet[WithAnnotations[HostedHarnessJob, _JobOwner]]":
    # The environments the list shows the viewer in ``workspace``, each with the agent it
    # tests: an agent counts exactly the rows its Environments tab lists.
    return with_metadata_agent(
        deduplicate_environment_rows(listed_environment_jobs()).filter(
            in_scope(workspace)
        )
    ).annotate(_owner=LIST_OWNER)


def _environments(
    workspace: Any,
) -> "QuerySet[WithAnnotations[HostedHarnessJob, _JobOwner]]":
    return listed_under_outer_agent(_environment_jobs(workspace))


def _in_environment_exists(workspace: Any) -> Q:
    """Index-friendly EXISTS split for ``listed_under_outer_agent`` on listed workspace jobs.

    Splitting the ``OR`` branches into separate ``EXISTS`` predicates lets PostgreSQL use
    the ``run_test.agent_definition_id`` and ``agent_version.agent_definition_id`` indexes
    instead of sequentially scanning ``simulate_hosted_harness_job`` for every outer agent row.
    """
    listed_ws = deduplicate_environment_rows(listed_environment_jobs()).filter(
        in_scope(workspace)
    )
    return Exists(
        listed_ws.filter(
            run_test__deleted=False, run_test__agent_definition_id=OuterRef("pk")
        )
    ) | (
        Exists(
            listed_ws.filter(
                run_test__isnull=True, agent_version__agent_definition_id=OuterRef("pk")
            )
        )
        | Exists(unversioned_under_outer_agent(listed_ws))
    )


def _tested_by_environment_exists() -> Q:
    """Index-friendly EXISTS split for any live environment testing the outer agent."""
    all_envs = environment_jobs()
    return Exists(
        all_envs.filter(
            run_test__deleted=False, run_test__agent_definition_id=OuterRef("pk")
        )
    ) | Exists(
        all_envs.filter(
            run_test__isnull=True, agent_version__agent_definition_id=OuterRef("pk")
        )
    )


def _observed_q() -> Q:
    return Q(
        production_project_id__isnull=False,
        production_project__deleted=False,
        production_project__simulation_agent__isnull=True,
    )


def annotate_agent_rows(
    queryset: QuerySet[AgentDefinition], *, workspace: Any
) -> QuerySet[AgentDefinition]:
    """The agent rows, each counting the environments the viewer in ``workspace`` lists."""
    from simulate.services.agent_versions import configured_connector_expression

    environments = _environments(workspace)
    first_environment = environments.order_by("created_at")
    stored_setups = AgentVersionSetup.no_workspace_objects.filter(
        agent_version__agent_definition=OuterRef("pk"),
        agent_version__deleted=False,
        status=AgentVersionSetup.Status.STORED,
    ).order_by("-agent_version__version_number")
    versions = AgentVersion.objects.filter(
        agent_definition=OuterRef("pk"), deleted=False
    )
    source_kind = KT("payload__source__kind")
    source_kinds = first_environment.annotate(kind=source_kind).values("kind")
    version_source_kinds = (
        HarnessAgentVersionRuntime.no_workspace_objects.filter(
            agent_definition=OuterRef("pk"),
            agent_version__deleted=False,
        )
        .order_by("-agent_version__version_number")
        .values("source_kind")
    )
    return queryset.annotate(
        _agent_kind=Subquery(stored_setups.values("agent_kind")[:1]),
        _version_source_kind=Subquery(version_source_kinds[:1]),
        _build_source_kind=Coalesce(
            Subquery(source_kinds[:1]),
            Subquery(version_source_kinds[:1]),
            output_field=CharField(),
        ),
        _version_count=Coalesce(
            Subquery(
                versions.values("agent_definition")
                .annotate(total=Count("id"))
                .values("total")
            ),
            0,
        ),
        _environment_count=Coalesce(
            Subquery(
                environments.values("_owner")
                .annotate(total=Count("id"))
                .values("total")
            ),
            0,
        ),
        _in_environment=_in_environment_exists(workspace),
        # Whatever still tests the agent, listed here or not, as the delete guard reads
        # it: the page offers Delete only when the server would delete.
        _tested_by_environment=_tested_by_environment_exists(),
    ).annotate(
        _source=Case(
            When(_agent_kind="source", then=F("_build_source_kind")),
            When(
                _agent_kind__isnull=True,
                _version_source_kind__in=[
                    HarnessAgentVersionRuntime.SourceKind.GITHUB,
                    HarnessAgentVersionRuntime.SourceKind.ARCHIVE,
                ],
                then=F("_version_source_kind"),
            ),
            When(
                _version_source_kind__in=[
                    HarnessAgentVersionRuntime.SourceKind.LIVEKIT,
                    HarnessAgentVersionRuntime.SourceKind.PHONE,
                ],
                then=F("_version_source_kind"),
            ),
            When(
                Q(provider__isnull=True) | Q(provider=""),
                then=F("_build_source_kind"),
            ),
            default=configured_connector_expression(),
            output_field=CharField(),
        ),
        _observed=Case(
            When(_observed_q(), then=Value(True)),
            default=Value(False),
            output_field=BooleanField(),
        ),
    )


def filter_agent_rows(
    queryset: QuerySet[AgentDefinition], filters: dict[str, list[str]]
) -> QuerySet[AgentDefinition]:
    for field, condition in _FILTER_CONDITIONS.items():
        if values := filters.get(field):
            queryset = queryset.filter(reduce(operator.or_, map(condition, values)))
    return queryset


def _listed_environment_kinds(
    agents: QuerySet[AgentDefinition], *, workspace: Any, with_kinds: bool
) -> list[tuple[UUID, str | None]]:
    """The agent and source kind of each environment listed for ``agents``, oldest first.

    The agents must equal ``_in_environment_exists`` and each agent's first kind the
    first row of ``_environments``, as ``annotate_agent_rows`` reads both;
    ``test_environments_filter_matches_the_correlated_reading`` and
    ``test_source_filter_matches_the_correlated_reading`` pin them.
    """
    population = agents.order_by().values("pk")
    named = (
        agents.order_by()
        .alias(_scope=workspace_scope("workspace_id"))
        .filter(
            pk=OuterRef("list_metadata_agent"),
            organization_id=OuterRef("organization_id"),
            _scope=OuterRef("list_workspace_scope"),
        )
    )
    owner = Case(
        When(run_test__isnull=False, then=F("run_test__agent_definition_id")),
        When(
            agent_version__isnull=False,
            then=F("agent_version__agent_definition_id"),
        ),
        default=F("list_metadata_agent"),
        output_field=UUIDField(),
    )
    rows = list(
        with_listing_class(
            with_metadata_agent(environment_jobs().filter(in_scope(workspace)))
        )
        .filter(Q(list_class__in=LISTED_CLASSES))
        .filter(
            Q(run_test__deleted=False, run_test__agent_definition_id__in=population)
            | Q(
                run_test__isnull=True,
                agent_version__agent_definition_id__in=population,
            )
            | (UNVERSIONED_BUILD & Q(Exists(named)))
        )
        .order_by("created_at", "id")
        .values_list(
            "id",
            "organization_id",
            "workspace_id",
            owner,
            KT("payload__source__kind")
            if with_kinds
            else Value(None, output_field=CharField()),
        )
    )
    if not rows:
        return []
    pending = pending_composition_keys(
        environment_jobs().filter(
            in_scope(workspace),
            organization_id__in={org_id for _, org_id, _, _, _ in rows},
        )
    )
    return [
        (agent_id, kind)
        for job_id, org_id, workspace_id, agent_id, kind in rows
        if (org_id, workspace_id, job_id) not in pending
    ]


def _first_listed_source_kinds(
    agents: QuerySet[AgentDefinition], *, workspace: Any, with_kinds: bool
) -> dict[UUID, str | None]:
    """The source kind of each agent's first listed environment; no entry without one."""
    first_kinds: dict[UUID, str | None] = {}
    for agent_id, kind in _listed_environment_kinds(
        agents, workspace=workspace, with_kinds=with_kinds
    ):
        first_kinds.setdefault(agent_id, kind)
    return first_kinds


def _first_kind_of(first_kinds: dict[UUID, str | None]) -> Case | Value:
    by_kind: dict[str, list[UUID]] = {}
    for agent_id, kind in first_kinds.items():
        if kind is not None:
            by_kind.setdefault(kind, []).append(agent_id)
    if not by_kind:
        return Value(None, output_field=CharField())
    return Case(
        *(When(id__in=ids, then=Value(kind)) for kind, ids in by_kind.items()),
        default=Value(None),
        output_field=CharField(),
    )


def _with_source(
    queryset: QuerySet[AgentDefinition], first_kinds: dict[UUID, str | None]
) -> QuerySet[AgentDefinition]:
    """Alias ``_f_source``, the source the list shows for each agent."""
    from simulate.services.agent_versions import configured_connector_expression

    stored_setups = AgentVersionSetup.no_workspace_objects.filter(
        agent_version__agent_definition=OuterRef("pk"),
        agent_version__deleted=False,
        status=AgentVersionSetup.Status.STORED,
    ).order_by("-agent_version__version_number")
    version_source_kinds = (
        HarnessAgentVersionRuntime.no_workspace_objects.filter(
            agent_definition=OuterRef("pk"),
            agent_version__deleted=False,
        )
        .order_by("-agent_version__version_number")
        .values("source_kind")
    )
    return queryset.alias(
        _f_agent_kind=Subquery(stored_setups.values("agent_kind")[:1]),
        _f_version_source_kind=Subquery(version_source_kinds[:1]),
        _f_build_source_kind=Coalesce(
            _first_kind_of(first_kinds),
            Subquery(version_source_kinds[:1]),
            output_field=CharField(),
        ),
    ).alias(
        _f_source=Case(
            When(_f_agent_kind="source", then=F("_f_build_source_kind")),
            When(
                _f_agent_kind__isnull=True,
                _f_version_source_kind__in=[
                    HarnessAgentVersionRuntime.SourceKind.GITHUB,
                    HarnessAgentVersionRuntime.SourceKind.ARCHIVE,
                ],
                then=F("_f_version_source_kind"),
            ),
            When(
                _f_version_source_kind__in=[
                    HarnessAgentVersionRuntime.SourceKind.LIVEKIT,
                    HarnessAgentVersionRuntime.SourceKind.PHONE,
                ],
                then=F("_f_version_source_kind"),
            ),
            When(
                Q(provider__isnull=True) | Q(provider=""),
                then=F("_f_build_source_kind"),
            ),
            default=configured_connector_expression(),
            output_field=CharField(),
        )
    )


def filter_agent_queryset(
    queryset: QuerySet[AgentDefinition],
    filters: dict[str, list[str]],
    *,
    workspace: Any,
) -> QuerySet[AgentDefinition]:
    """Filter ``queryset`` by ``filters`` while only attaching annotations the active filters need.

    Display-only columns are hydrated after pagination by ``hydrate_agent_rows`` so count and
    pagination queries never execute 20 correlated subplans across non-page rows.
    """
    if values := filters.get("agent_type"):
        queryset = queryset.filter(agent_type__in=values)
    if values := filters.get("observe"):
        obs_q = Q()
        for value in values:
            obs_q |= _observed_q() if value == "linked" else ~_observed_q()
        queryset = queryset.filter(obs_q)
    environment_values = set(filters.get("environments") or ())
    narrows_environments = environment_values in ({"with"}, {"without"})
    source_filter = filters.get("source")
    first_kinds = (
        _first_listed_source_kinds(
            queryset, workspace=workspace, with_kinds=bool(source_filter)
        )
        if narrows_environments or source_filter
        else {}
    )
    if environment_values == {"with"}:
        queryset = queryset.filter(id__in=list(first_kinds))
    elif environment_values == {"without"}:
        queryset = queryset.exclude(id__in=list(first_kinds))
    if values := source_filter:
        source_values = [
            item for value in values for item in AGENT_SOURCE_VALUES[value]
        ]
        queryset = _with_source(queryset, first_kinds).filter(  # type: ignore[misc]
            _f_source__in=source_values
        )
    return queryset


def _environment_count_of(owners: Iterable[UUID]) -> Case | None:
    by_count: dict[int, list[UUID]] = {}
    for agent_id, count in Counter(owners).items():
        by_count.setdefault(count, []).append(agent_id)
    if not by_count:
        return None
    return Case(
        *(When(id__in=ids, then=Value(count)) for count, ids in by_count.items()),
        default=Value(0),
        output_field=IntegerField(),
    )


def order_agent_queryset(
    queryset: QuerySet[AgentDefinition],
    ordering: str | None,
    *,
    workspace: Any,
    first: Sequence[str] = (),
) -> QuerySet[AgentDefinition]:
    """Order ``queryset`` by one of ``AGENT_LIST_ORDERINGS`` as the list shows the column.

    ``first`` holds the keys that rank above it. Agents with no value come last either
    way, and equal ones keep the default order, so pages never repeat or drop a row.
    """
    name = (ordering or "").removeprefix("-")
    descending = (ordering or "").startswith("-")
    keys: tuple[Any, ...] = ()
    if name in ("created_at", "updated_at"):
        keys = (F(name),)
    elif name == "agent_name":
        keys = (NullIf(Lower("agent_name"), Value("")),)
    elif name == "agent_type":
        keys = (
            NullIf(F("agent_type"), Value("")),
            Case(When(inbound=True, then=Value(0)), default=Value(1)),
        )
    elif name == "latest_version":
        keys = (
            Subquery(
                AgentVersion.objects.filter(
                    agent_definition=OuterRef("pk"), deleted=False
                )
                .order_by("-version_number")
                .values("version_number")[:1]
            ),
        )
    elif name == "observe_project":
        keys = (
            Case(
                When(_observed_q(), then=Lower("production_project__name")),
                default=Value(None),
                output_field=CharField(),
            ),
        )
    elif name == "environment_count":
        listed = _listed_environment_kinds(
            queryset, workspace=workspace, with_kinds=False
        )
        count = _environment_count_of(agent_id for agent_id, _ in listed)
        keys = () if count is None else (count,)
    elif name == "source":
        first_kinds = _first_listed_source_kinds(
            queryset, workspace=workspace, with_kinds=True
        )
        queryset = _with_source(queryset, first_kinds)
        keys = (
            Func(
                Value(
                    list(AGENT_SOURCES_BY_LABEL), output_field=ArrayField(TextField())
                ),
                Cast("_f_source", TextField()),
                function="ARRAY_POSITION",
                output_field=IntegerField(),
            ),
        )
    return queryset.order_by(
        *first,
        *(OrderBy(key, descending=descending, nulls_last=True) for key in keys),
        "-updated_at",
        "-created_at",
        "-id",
    )


def public_benchmark_placeholder_ids(
    organization: Any,
    *,
    workspace: Any,
) -> list[UUID]:
    """Return AgentDefinition IDs of synthetic runner stubs created when locking a public benchmark.

    Evaluated in a single narrow query so the paginated AgentDefinition query stays free of
    ``simulate_hosted_harness_job`` subplans and keeps constant query count across page sizes.
    """
    jobs = HostedHarnessJob.no_workspace_objects.filter(
        organization=organization,
        payload__source__kind="public_benchmark",
        run_test__agent_definition__isnull=False,
    ).filter(
        Q(run_test__agent_definition__provider__isnull=True)
        | Q(run_test__agent_definition__provider="")
    )
    if workspace is not None:
        jobs = jobs.filter(workspace=workspace)
    candidate_ids = list(
        jobs.values_list("run_test__agent_definition_id", flat=True).distinct()
    )
    if not candidate_ids:
        return []
    real_runtime_ids = set(
        HarnessAgentVersionRuntime.no_workspace_objects.filter(
            agent_definition_id__in=candidate_ids,
            agent_version__deleted=False,
            source_kind__in=[
                HarnessAgentVersionRuntime.SourceKind.GITHUB,
                HarnessAgentVersionRuntime.SourceKind.ARCHIVE,
                HarnessAgentVersionRuntime.SourceKind.LIVEKIT,
                HarnessAgentVersionRuntime.SourceKind.PHONE,
            ],
        ).values_list("agent_definition_id", flat=True)
    )
    return [agent_id for agent_id in candidate_ids if agent_id not in real_runtime_ids]


def _owned_environment_rows(
    agents: Sequence[AgentDefinition],
) -> tuple[
    dict[UUID, list[tuple[Any, ...]]],
    dict[UUID, bool],
]:
    """Fetch narrow environment rows owned by ``agent_ids`` via single-column index lookups.

    Avoids ``OR`` across two ``LEFT OUTER JOIN``s on ``simulate_hosted_harness_job``, which
    otherwise forces a sequential scan of every job in the workspace per agent.
    """
    agent_ids = [agent.id for agent in agents]
    if not agent_ids:
        return {}, {}
    av_to_agent = dict(
        AgentVersion._base_manager.filter(
            agent_definition_id__in=agent_ids
        ).values_list("id", "agent_definition_id")
    )
    rt_to_agent = dict(
        RunTest.no_workspace_objects.filter(
            agent_definition_id__in=agent_ids, deleted=False
        ).values_list("id", "agent_definition_id")
    )
    agent_ids_by_scope: dict[tuple[Any, Any], list[UUID]] = {}
    for agent in agents:
        if not agent.deleted:
            agent_ids_by_scope.setdefault(
                (agent.organization_id, agent.workspace_id), []
            ).append(agent.id)
    branch = Q()
    if av_to_agent:
        branch |= Q(run_test_id__isnull=True, agent_version_id__in=list(av_to_agent))
    if rt_to_agent:
        branch |= Q(run_test_id__in=list(rt_to_agent))
    for (org_id, workspace_id), scoped_ids in agent_ids_by_scope.items():
        branch |= UNVERSIONED_BUILD & Q(
            organization_id=org_id,
            workspace_id=workspace_id,
            list_metadata_agent__in=scoped_ids,
        )
    if not branch:
        return {}, {}

    fetched = list(
        with_listing_class(with_metadata_agent(environment_jobs()))
        .filter(branch)
        .order_by("created_at", "id")
        .values_list(
            "id",
            "name",
            "workspace_id",
            "organization_id",
            "run_test_id",
            "agent_version_id",
            "suite_version_id",
            F("list_class"),
            _environment_refs(),
            Case(
                When(UNVERSIONED_BUILD, then=F("list_metadata_agent")),
                default=Value(None),
                output_field=UUIDField(),
            ),
        )
    )
    listed_scopes = {(row[3], row[2]) for row in fetched if row[7] in LISTED_CLASSES}
    pending = (
        pending_composition_keys(
            environment_jobs().filter(
                reduce(
                    operator.or_,
                    (
                        Q(organization_id=org_id) & _exact_workspace(workspace_id)
                        for org_id, workspace_id in listed_scopes
                    ),
                )
            )
        )
        if listed_scopes
        else set()
    )
    rows = [
        (
            *row[:3],
            *row[4:7],
            row[7] in LISTED_CLASSES and (row[3], row[2], row[0]) not in pending,
            *row[8],
            row[9],
        )
        for row in fetched
    ]
    by_owner: dict[UUID, list[tuple[Any, ...]]] = {}
    tested: dict[UUID, bool] = {}
    for row in rows:
        run_test_id: UUID | None = row[3]
        agent_version_id: UUID | None = row[4]
        if run_test_id is not None:
            owner = rt_to_agent.get(run_test_id)
        elif agent_version_id is not None:
            owner = av_to_agent.get(agent_version_id)
        else:
            owner = row[11]
        if owner is None:
            continue
        if run_test_id is not None or agent_version_id is not None:
            tested[owner] = True
        by_owner.setdefault(owner, []).append(row)
    return by_owner, tested


def _resolve_agent_source(
    agent: AgentDefinition,
    *,
    agent_kind: str | None,
    version_source_kind: str | None,
    build_source_kind: str | None,
) -> str | None:
    from simulate.services.agent_versions import _configured_connector

    if agent_kind == "source":
        return build_source_kind
    if agent_kind is None and version_source_kind in (
        HarnessAgentVersionRuntime.SourceKind.GITHUB,
        HarnessAgentVersionRuntime.SourceKind.ARCHIVE,
    ):
        return version_source_kind
    if version_source_kind in (
        HarnessAgentVersionRuntime.SourceKind.LIVEKIT,
        HarnessAgentVersionRuntime.SourceKind.PHONE,
    ):
        return version_source_kind
    if not agent.provider:
        return build_source_kind
    return _configured_connector(agent) or None


def hydrate_agent_rows(
    agents: Sequence[AgentDefinition],
    *,
    workspace: Any,
    include_versions: bool = True,
) -> tuple[dict[UUID, list[dict[str, str]]], dict[UUID, list[tuple[UUID, str, Any]]]]:
    """Populate the exact annotated attributes expected by agent serializers in batched queries.

    Returns ``(env_refs_by_agent, listed_envs_by_agent)`` where ``listed_envs_by_agent`` holds
    ``(env_id, env_name, suite_version_id)`` tuples in ``(created_at, id)`` order so callers
    like ``agent_must_pass_summary`` can reuse the same read without re-querying jobs.
    """
    agent_list = list(agents)
    if not agent_list:
        return {}, {}
    agent_ids = [agent.id for agent in agent_list]
    ws_id = workspace.id if workspace is not None else None

    version_counts: dict[UUID, int] = {}
    latest_versions: dict[UUID, tuple[int, UUID]] = {}
    managed_agent_ids: set[UUID] = set()
    if include_versions:
        # One read for the page: which agents an environment made and manages.
        managed_agent_ids = set(
            HarnessAgentVersionRuntime._base_manager.filter(
                agent_definition_id__in=agent_ids,
                agent_payload__definition_owner="environment",
            ).values_list("agent_definition_id", flat=True)
        )
        for vid, aid, vnum in (
            AgentVersion.objects.filter(
                agent_definition_id__in=agent_ids, deleted=False
            )
            .order_by("agent_definition_id", "-version_number")
            .values_list("id", "agent_definition_id", "version_number")
        ):
            version_counts[aid] = version_counts.get(aid, 0) + 1
            if aid not in latest_versions:
                latest_versions[aid] = (vnum, vid)

    agent_kinds = dict(
        AgentVersionSetup.no_workspace_objects.filter(
            agent_version__agent_definition_id__in=agent_ids,
            agent_version__deleted=False,
            status=AgentVersionSetup.Status.STORED,
        )
        .order_by(
            "agent_version__agent_definition_id", "-agent_version__version_number"
        )
        .distinct("agent_version__agent_definition_id")
        .values_list("agent_version__agent_definition_id", "agent_kind")
    )
    version_source_kinds = dict(
        HarnessAgentVersionRuntime.no_workspace_objects.filter(
            agent_definition_id__in=agent_ids,
            agent_version__deleted=False,
        )
        .order_by("agent_definition_id", "-agent_version__version_number")
        .distinct("agent_definition_id")
        .values_list("agent_definition_id", "source_kind")
    )
    env_rows_by_owner, tested_by_owner = _owned_environment_rows(agent_list)

    refs: dict[UUID, list[dict[str, str]]] = {}
    listed_envs_by_agent: dict[UUID, list[tuple[UUID, str, Any]]] = {}

    for agent in agent_list:
        aid = agent.id
        owner_rows = env_rows_by_owner.get(aid) or []
        in_ws_listed = [
            row
            for row in owner_rows
            if row[6] and (row[2] is None if ws_id is None else row[2] == ws_id)
        ]
        first_source_kind = in_ws_listed[0][10] if in_ws_listed else None
        v_source_kind = version_source_kinds.get(aid)
        build_source_kind = (
            first_source_kind if first_source_kind is not None else v_source_kind
        )
        kind = agent_kinds.get(aid)
        source = _resolve_agent_source(
            agent,
            agent_kind=kind,
            version_source_kind=v_source_kind,
            build_source_kind=build_source_kind,
        )
        listed_tuples: list[tuple[UUID, str, Any]] = []
        env_refs: list[dict[str, str]] = []
        for row in in_ws_listed:
            job_id, name, _, _, _, suite_ver_id, _, ref_an, ref_n, ref_repo, _, _ = row
            resolved_name = _environment_name(job_id, name, ref_an, ref_n, ref_repo)
            listed_tuples.append((job_id, resolved_name, suite_ver_id))
            if len(env_refs) < ENVIRONMENTS_PER_ROW:
                env_refs.append({"id": str(job_id), "name": resolved_name})
        if env_refs:
            refs[aid] = env_refs
        listed_envs_by_agent[aid] = listed_tuples

        agent_obj: Any = agent
        agent_obj._agent_kind = kind
        agent_obj._version_source_kind = v_source_kind
        agent_obj._build_source_kind = build_source_kind
        agent_obj._source = source
        agent_obj._environment_count = len(in_ws_listed)
        agent_obj._in_environment = bool(in_ws_listed)
        agent_obj._tested_by_environment = bool(tested_by_owner.get(aid, False))
        if include_versions:
            latest = latest_versions.get(aid)
            agent_obj._managed_by_environment = aid in managed_agent_ids
            agent_obj._version_count = version_counts.get(aid, 0)
            agent_obj._latest_version = latest[0] if latest else None
            agent_obj._latest_version_id = latest[1] if latest else None

    return refs, listed_envs_by_agent


def agent_runtime_flags(agent: AgentDefinition) -> tuple[bool, bool, bool]:
    """Read ``(environment_owned, connected_agent, found_check_required)``."""
    from simulate.services.agent_connect import has_bound_environment
    from simulate.services.harness_agent_versions import CONNECTED_OWNER

    code_sources = (
        HarnessAgentVersionRuntime.SourceKind.GITHUB,
        HarnessAgentVersionRuntime.SourceKind.ARCHIVE,
    )
    need_found_check = agent.found_checked_at is None
    managed = False
    connected = False
    found_req = False
    for deleted, trigger, source_kind, owner in (
        HarnessAgentVersionRuntime._base_manager.filter(agent_definition_id=agent.id)
        .annotate(_def_owner=KT("agent_payload__definition_owner"))
        .values_list("deleted", "trigger", "source_kind", "_def_owner")
    ):
        if owner == "environment":
            managed = True
        elif owner == CONNECTED_OWNER:
            connected = True
        if (
            need_found_check
            and not deleted
            and trigger == HarnessAgentVersionRuntime.Trigger.CONNECT
            and source_kind in code_sources
        ):
            found_req = True
    if found_req and has_bound_environment(agent.id):
        found_req = False
    return managed, connected, found_req


def environment_refs(
    agents: list[AgentDefinition], *, workspace: Any
) -> dict[UUID, list[dict[str, str]]]:
    if not agents:
        return {}
    ws_id = workspace.id if workspace is not None else None
    env_rows_by_owner, _ = _owned_environment_rows(agents)
    refs: dict[UUID, list[dict[str, str]]] = {}
    for owner, owner_rows in env_rows_by_owner.items():
        entries: list[dict[str, str]] = []
        for row in owner_rows:
            if not row[6]:
                continue
            if not (row[2] is None if ws_id is None else row[2] == ws_id):
                continue
            job_id, name, _, _, _, _, _, ref_an, ref_n, ref_repo, _, _ = row
            entries.append(
                {
                    "id": str(job_id),
                    "name": _environment_name(job_id, name, ref_an, ref_n, ref_repo),
                }
            )
            if len(entries) >= ENVIRONMENTS_PER_ROW:
                break
        if entries:
            refs[owner] = entries
    return refs


def agent_must_pass_summary(
    agent: AgentDefinition,
    *,
    workspace: Any,
    listed_environments: Sequence[tuple[UUID, str, Any]] | None = None,
) -> dict[str, Any]:
    """Total must-pass scenarios across ``agent``'s visible environments."""
    if listed_environments is None:
        environments = list(
            listed_under_any(
                listed_environment_jobs().filter(in_scope(workspace)), [agent.id]
            )
            .only("id", "name", "payload", "suite_version_id")
            .order_by("created_at", "id")
        )
        env_tuples = [
            (env.id, environment_name(env), env.suite_version_id)
            for env in environments
        ]
    else:
        env_tuples = list(listed_environments)
    if not env_tuples:
        return {"total": 0, "environments": []}
    suite_ids = [suite_id for _, _, suite_id in env_tuples if suite_id is not None]
    counts_by_suite: dict[Any, int] = {}
    if suite_ids:
        counts_by_suite = dict(
            HarnessSuiteMember.no_workspace_objects.filter(
                suite_version_id__in=suite_ids,
                content__must_pass=True,
            )
            .order_by()
            .values("suite_version_id")
            .annotate(total=Count("id"))
            .values_list("suite_version_id", "total")
        )
    env_rows = [
        {
            "id": str(env_id),
            "name": env_name,
            "count": int(counts_by_suite.get(suite_id, 0)),
        }
        for env_id, env_name, suite_id in env_tuples
    ]
    return {
        "total": sum(row["count"] for row in env_rows),
        "environments": env_rows,
    }


def observability_on(agent: AgentDefinition) -> bool:
    row = agent.observability_provider
    return bool(row and row.enabled and not row.deleted and not row.project.deleted)


def observe_project(
    agent: AgentDefinition, kind: str | None = None
) -> dict[str, str] | None:
    """The Observe project the agent's production traces or calls land in.

    ``AgentDefinition.production_project`` is the single source of truth for
    every agent kind (code, hosted voice, endpoint, and phone).
    """
    del kind  # Retained for caller compatibility; production_project is unified.
    if agent.production_project_id is None:
        return None
    if AgentDefinition.production_project.is_cached(agent):
        project = agent.production_project
    else:
        project = (
            Project.no_workspace_objects.filter(
                pk=agent.production_project_id,
                deleted=False,
            )
            .only("id", "name", "deleted", "simulation_agent_id")
            .first()
        )
    if project is None or project.deleted or project.simulation_agent_id is not None:
        return None
    return {"id": str(project.id), "name": project.name}


_HAS_TRACES_CACHE_KEY = "simulate:observe_project_has_traces:{project_id}"
_HAS_TRACES_TRUE_TTL_SECONDS = 60
_HAS_TRACES_FALSE_TTL_SECONDS = 15


def observe_project_detail(agent: AgentDefinition) -> dict[str, Any] | None:
    """Detail-only ``observe_project`` ref enriched with bounded ``has_traces``."""
    ref = observe_project(agent)
    if ref is None:
        return None
    cache_key = _HAS_TRACES_CACHE_KEY.format(project_id=ref["id"])
    cached: bool | None = None
    try:
        cached = cache.get(cache_key)
    except Exception:  # noqa: BLE001 - fail open if cache backend is unavailable
        cached = None
    if isinstance(cached, bool):
        return {**ref, "has_traces": cached}
    has_traces = project_has_traces(ref["id"])
    if isinstance(has_traces, bool):
        ttl = (
            _HAS_TRACES_TRUE_TTL_SECONDS
            if has_traces
            else _HAS_TRACES_FALSE_TTL_SECONDS
        )
        try:
            cache.set(cache_key, has_traces, timeout=ttl)
        except Exception:  # noqa: BLE001 - fail open if cache backend is unavailable
            logging.getLogger(__name__).debug(
                "observe_project_has_traces_cache_set_failed", exc_info=True
            )
    return {**ref, "has_traces": has_traces}


def testing_environment_counts(agent_ids: list[UUID]) -> dict[UUID, int]:
    """How many environments test each agent, in any workspace and whether or not the
    list shows them, keyed by agent id; absent when none. For the delete guard: what
    still tests an agent, not what one viewer's tab lists."""
    rows = (
        environment_jobs()
        .annotate(_owner=OWNER)
        .filter(_owner__in=agent_ids)
        .values("_owner")
        .annotate(total=Count("id"))
    )
    return {row["_owner"]: row["total"] for row in rows}


def version_list_context(versions: list[AgentVersion]) -> dict[str, Any]:
    """What the versions list needs beside each row: its side row, how many
    environments have it as their default, and its attached library skills."""
    if not versions:
        return {
            "runtimes": {},
            "environments_count": {},
            "library_skills": {},
            "reading_environments": {},
            "can_settle_connector": {},
        }
    from simulate.models import HarnessAgentVersionRuntime
    from simulate.services.agent_skills import resolve_version_skills
    from simulate.services.harness_design_review import reading_environments
    from simulate.services.hosted_harness import current_agent_versions

    ids = [version.id for version in versions]
    runtimes = {
        runtime.agent_version_id: runtime
        for runtime in HarnessAgentVersionRuntime.no_workspace_objects.filter(
            agent_version_id__in=ids
        ).defer("credential_blob", "diff")
    }
    following = {
        definition_id: version.id
        for definition_id, version in current_agent_versions(
            version.agent_definition_id for version in versions
        ).items()
        if version.id in ids
    }
    # Pre-resolve matching non-deleted RunTests via narrow indexed lookups so
    # HostedHarnessJob filtering avoids a 3-way OR LEFT OUTER JOIN across RunTest.
    rt_filter = Q(agent_version_id__in=ids)
    if following:
        rt_filter |= Q(
            agent_version__isnull=True, agent_definition_id__in=list(following)
        )
    rt_to_version: dict[UUID, UUID] = {}
    for rt_id, rt_version_id, rt_def_id in RunTest.no_workspace_objects.filter(
        rt_filter, deleted=False
    ).values_list("id", "agent_version_id", "agent_definition_id"):
        target_vid = (
            rt_version_id if rt_version_id is not None else following.get(rt_def_id)
        )
        if target_vid is not None:
            rt_to_version[rt_id] = target_vid

    direct_counts: dict[UUID, int] = {}
    for av_id, job_rt_id in (
        environment_jobs()
        .filter(agent_version_id__in=ids)
        .filter(Q(run_test_id__isnull=True) | Q(run_test__deleted=False))
        .values_list("agent_version_id", "run_test_id")
    ):
        del job_rt_id
        if av_id is not None:
            direct_counts[av_id] = direct_counts.get(av_id, 0) + 1

    if rt_to_version:
        for linked_rt_id in (
            environment_jobs()
            .filter(agent_version__isnull=True, run_test_id__in=list(rt_to_version))
            .values_list("run_test_id", flat=True)
        ):
            linked_vid = rt_to_version.get(linked_rt_id)
            if linked_vid is not None:
                direct_counts[linked_vid] = direct_counts.get(linked_vid, 0) + 1

    can_settle: dict[UUID, bool] = {}
    passed_auto = [
        (vid, runtime)
        for vid, runtime in runtimes.items()
        if runtime.preflight_status == HarnessAgentVersionRuntime.PreflightStatus.PASSED
        and str((runtime.agent_payload or {}).get("connector") or "auto")
        .strip()
        .lower()
        == "auto"
    ]
    if passed_auto:
        from simulate.models.agent_definition import ProviderCredentials
        from simulate.services.harness_agent_versions import (
            settleable_provider_connector,
        )

        def_ids = {runtime.agent_definition_id for _, runtime in passed_auto}
        definitions_by_id = {
            row.id: row
            for row in AgentDefinition._base_manager.filter(id__in=def_ids).only(
                "id", "agent_type", "provider", "deleted"
            )
        }
        legacy_vids = [
            vid
            for vid, runtime in passed_auto
            if not (runtime.credential_fingerprints or {})
        ]
        provider_row_vids = (
            set(
                ProviderCredentials.objects.filter(
                    agent_version_id__in=legacy_vids
                ).values_list("agent_version_id", flat=True)
            )
            if legacy_vids
            else set()
        )
        for vid, runtime in passed_auto:
            can_settle[vid] = (
                settleable_provider_connector(
                    runtime,
                    definition=definitions_by_id.get(runtime.agent_definition_id),
                    has_provider_row=vid in provider_row_vids,
                )
                is not None
            )

    return {
        "runtimes": runtimes,
        "environments_count": direct_counts,
        "library_skills": resolve_version_skills(versions),
        "reading_environments": reading_environments(versions),
        "can_settle_connector": can_settle,
    }


def environments_testing(version: AgentVersion) -> int:
    """How many environments have this version as their default."""
    return HostedHarnessJob.no_workspace_objects.filter(
        agent_version=version,
        run_test__deleted=False,
        environment__isnull=True,
        deleted=False,
    ).count()


def recent_agent_runs(agent: AgentDefinition, limit: int) -> list[dict[str, Any]]:
    # A run of a deleted test or environment links to a page that no longer
    # exists, and the environment count already leaves those environments out.
    executions = list(
        user_executions()
        .filter(agent_definition=agent, run_test__deleted=False)
        .exclude(hosted_harness_job__deleted=True)
        .exclude(hosted_harness_job__environment__deleted=True)
        .select_related("agent_version", "run_test")
        .order_by("-created_at")[:limit]
    )
    summaries = run_summaries(executions)
    return [summaries[execution.id] for execution in executions]
