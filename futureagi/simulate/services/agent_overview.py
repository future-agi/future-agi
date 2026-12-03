import operator
from functools import reduce
from typing import TYPE_CHECKING, Any, TypedDict
from uuid import UUID

from django.db.models import (
    BooleanField,
    Case,
    CharField,
    Count,
    Exists,
    F,
    OuterRef,
    Q,
    QuerySet,
    Subquery,
    Value,
    When,
    Window,
)
from django.db.models.fields.json import KT
from django.db.models.functions import Coalesce, RowNumber

from simulate.constants.agent_filters import AGENT_SOURCE_VALUES
from simulate.models import (
    AgentDefinition,
    AgentVersion,
    AgentVersionSetup,
    HarnessAgentVersionRuntime,
    HostedHarnessJob,
)
from simulate.selectors.agent_environments import (
    OWNER,
    environment_jobs,
    in_scope,
    listed_environment_jobs,
    owned_by,
)
from simulate.selectors.runs import user_executions
from simulate.services.harness_environment import environment_name, run_summaries
from tracer.models.observability_provider import ProviderChoices

if TYPE_CHECKING:
    from django_stubs_ext import WithAnnotations

ENVIRONMENTS_PER_ROW = 5

HOSTED_PROVIDERS = frozenset(
    {
        ProviderChoices.VAPI.value,
        ProviderChoices.RETELL.value,
        ProviderChoices.BLAND.value,
        ProviderChoices.ELEVEN_LABS.value,
    }
)

_OBSERVE_LINKED = Q(
    observability_provider__enabled=True,
    observability_provider__deleted=False,
    observability_provider__project__deleted=False,
)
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


class _JobOwner(TypedDict):
    _owner: Any


def _environment_jobs(
    workspace: Any,
) -> "QuerySet[WithAnnotations[HostedHarnessJob, _JobOwner]]":
    # The environments the list shows the viewer in ``workspace``, each with the agent it
    # tests: an agent counts exactly the rows its Environments tab lists.
    return listed_environment_jobs().filter(in_scope(workspace)).annotate(_owner=OWNER)


def _environments(
    workspace: Any,
) -> "QuerySet[WithAnnotations[HostedHarnessJob, _JobOwner]]":
    return _environment_jobs(workspace).filter(_owner=OuterRef("pk"))


def annotate_agent_rows(
    queryset: QuerySet[AgentDefinition], *, workspace: Any
) -> QuerySet[AgentDefinition]:
    """The agent rows, each counting the environments the viewer in ``workspace`` lists."""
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
        _in_environment=Exists(environments),
        # Whatever still tests the agent, listed here or not, as the delete guard reads
        # it: the page offers Delete only when the server would delete.
        _tested_by_environment=Exists(
            environment_jobs().filter(owned_by(OuterRef("pk")))
        ),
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
            default=F("provider"),
            output_field=CharField(),
        ),
        _observed=Case(
            When(
                _agent_kind="source",
                production_project__deleted=False,
                then=Value(True),
            ),
            When(_agent_kind="source", then=Value(False)),
            When(_OBSERVE_LINKED, then=Value(True)),
            When(
                ~Q(_agent_kind="hosted")
                & ~Q(_agent_kind__isnull=True, provider__in=HOSTED_PROVIDERS),
                production_project__deleted=False,
                then=Value(True),
            ),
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


def environment_refs(
    agents: list[AgentDefinition], *, workspace: Any
) -> dict[UUID, list[dict[str, str]]]:
    refs: dict[UUID, list[dict[str, str]]] = {}
    jobs = (
        _environment_jobs(workspace)
        .filter(_owner__in=[agent.id for agent in agents])
        .annotate(
            position=Window(
                RowNumber(),
                partition_by=F("_owner"),
                order_by=[F("created_at").asc(), F("id").asc()],
            )
        )
        .filter(position__lte=ENVIRONMENTS_PER_ROW)
        .order_by("created_at", "id")
    )
    for job in jobs:
        refs.setdefault(job._owner, []).append(
            {"id": str(job.id), "name": environment_name(job)}
        )
    return refs


def observability_on(agent: AgentDefinition) -> bool:
    row = agent.observability_provider
    return bool(row and row.enabled and not row.deleted and not row.project.deleted)


def is_hosted_agent(agent: AgentDefinition, kind: str | None) -> bool:
    """True for a managed hosted-voice agent whose Observe project is created by
    the observability switch rather than linked manually."""
    if kind == "hosted":
        return True
    if kind in ("source", "endpoint"):
        return False
    return (agent.provider or "").strip() in HOSTED_PROVIDERS


def observe_project(agent: AgentDefinition, kind: str | None) -> dict[str, str] | None:
    """The Observe project the agent's production traces or calls land in.

    Managed observability wins for hosted agents or when enabled on a non-code
    agent; otherwise a code, endpoint, or unsetup non-hosted agent uses the
    production project the user linked.
    """
    if is_hosted_agent(agent, kind):
        if observability_on(agent) and agent.observability_provider is not None:
            project = agent.observability_provider.project
            return {"id": str(project.id), "name": project.name}
        return None
    if (
        kind != "source"
        and observability_on(agent)
        and agent.observability_provider is not None
    ):
        managed = agent.observability_provider.project
        return {"id": str(managed.id), "name": managed.name}
    linked = agent.production_project
    if linked is None or linked.deleted:
        return None
    return {"id": str(linked.id), "name": linked.name}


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
    """What the versions list needs beside each row: its side row and how many
    environments have it as their default."""
    from simulate.models import HarnessAgentVersionRuntime

    ids = [version.id for version in versions]
    runtimes = {
        runtime.agent_version_id: runtime
        for runtime in HarnessAgentVersionRuntime.no_workspace_objects.filter(
            agent_version_id__in=ids
        ).defer("credential_blob", "diff")
    }
    counts = (
        HostedHarnessJob.no_workspace_objects.filter(
            agent_version_id__in=ids,
            run_test__deleted=False,
            environment__isnull=True,
            deleted=False,
        )
        .values("agent_version_id")
        .annotate(total=Count("id"))
    )
    return {
        "runtimes": runtimes,
        "environments_count": {row["agent_version_id"]: row["total"] for row in counts},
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
