"""The environments a user sees, and the agent each one tests.

The Environments list, an agent's Environments tab and its count, and the environments a
production change reaches all start from these, so they agree on which builds are an
agent's.
"""

import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, TypeVar

from django.db.models import (
    Case,
    Exists,
    F,
    Func,
    IntegerField,
    OuterRef,
    Q,
    QuerySet,
    Subquery,
    TextField,
    UUIDField,
    Value,
    When,
)
from django.db.models.fields.json import KT, KeyTransform
from django.db.models.functions import Cast, Coalesce

from simulate.constants.hosted_harness import DELETE_CANCEL_REASON
from simulate.models import AgentDefinition, AgentVersion, HostedHarnessJob
from tfc.utils.base_viewset import no_rows_q, withholds_workspace_rows

if TYPE_CHECKING:
    from accounts.models import Organization
    from accounts.models.workspace import Workspace

_Jobs = TypeVar("_Jobs", bound=QuerySet[Any])

# Automatic adaptations are the pending run until the worker records an execution.
# They remain visible on failure; inspection and browser lifetime do not own dispatch.
UNSTARTED_AUTO = Q(
    payload__metadata__adaptation__mode="run",
    payload__metadata__adaptation_result__run__isnull=True,
)
AUTO_FAILED = UNSTARTED_AUTO & (
    Q(state__in=[HostedHarnessJob.State.FAILED, HostedHarnessJob.State.CANCELED])
    | Q(payload__metadata__adaptation_result__run_failure__isnull=False)
    | Q(payload__metadata__adaptation_result__compose__isnull=False)
)
# JSON path lookup: adaptation__isnull tests the nested value, not a key named isnull.
LISTED = (
    (
        Q(payload__metadata__adaptation__isnull=True)
        | (
            Q(payload__metadata__adaptation__mode="review")
            & ~Q(state=HostedHarnessJob.State.COMPLETED)
        )
        | UNSTARTED_AUTO
    )
    & Q(payload__metadata__benchmark_job__isnull=True)
    & Q(payload__metadata__env_hub_job__isnull=True)
)

LISTED_BIT = 1
UNSTARTED_AUTO_BIT = 2
AUTO_FAILED_BIT = 4
_CLASS_CODES = range(8)
LISTED_CLASSES = tuple(code for code in _CLASS_CODES if code & LISTED_BIT)
UNSTARTED_AUTO_CLASSES = tuple(
    code for code in _CLASS_CODES if code & UNSTARTED_AUTO_BIT
)
AUTO_FAILED_CLASSES = tuple(code for code in _CLASS_CODES if code & AUTO_FAILED_BIT)
NOT_AUTOMATIC_CLASSES = tuple(
    code for code in _CLASS_CODES if not code & UNSTARTED_AUTO_BIT
)

_COMPLETED = HostedHarnessJob.State.COMPLETED.value
_FAILED = HostedHarnessJob.State.FAILED.value
_CANCELED = HostedHarnessJob.State.CANCELED.value
_UNSTARTED_AUTO_SQL = (
    "(m #> '{adaptation,mode}') = '\"run\"'::jsonb "
    "AND (m #> '{adaptation_result,run}') IS NULL"
)
_LISTED_SQL = (
    "((m #> '{adaptation}') IS NULL "
    "OR ((m #> '{adaptation,mode}') = '\"review\"'::jsonb "
    f"AND NOT (s = '{_COMPLETED}')) "
    f"OR ({_UNSTARTED_AUTO_SQL})) "
    "AND (m #> '{benchmark_job}') IS NULL "
    "AND (m #> '{env_hub_job}') IS NULL"
)
_AUTO_FAILED_SQL = (
    f"{_UNSTARTED_AUTO_SQL} AND (s IN ('{_FAILED}', '{_CANCELED}') "
    "OR (m #> '{adaptation_result,run_failure}') IS NOT NULL "
    "OR (m #> '{adaptation_result,compose}') IS NOT NULL)"
)
_LISTING_CLASS_SQL = (
    f"(SELECT CASE WHEN {_LISTED_SQL} THEN {LISTED_BIT} ELSE 0 END"
    f" + CASE WHEN {_UNSTARTED_AUTO_SQL} THEN {UNSTARTED_AUTO_BIT} ELSE 0 END"
    f" + CASE WHEN {_AUTO_FAILED_SQL} THEN {AUTO_FAILED_BIT} ELSE 0 END"
    " FROM (SELECT %(expressions)s OFFSET 0) AS listing (m, s))"
)


def listing_class() -> Func:
    """``LISTED``, ``UNSTARTED_AUTO`` and ``AUTO_FAILED`` as the bits of one number, so a
    row's metadata is read once.

    ``_LISTING_CLASS_SQL`` repeats those three rules in SQL: change a rule in both places.
    ``test_listing_class_matches_the_listed_and_automatic_rules_row_by_row`` pins them.
    """
    return Func(
        KeyTransform("metadata", "payload"),
        F("state"),
        template=_LISTING_CLASS_SQL,
        output_field=IntegerField(),
    )


def with_listing_class(queryset: _Jobs) -> _Jobs:
    """Alias ``list_class``, the row's ``listing_class``.

    ``list_class__in`` with ``LISTED_CLASSES``, ``UNSTARTED_AUTO_CLASSES`` or
    ``AUTO_FAILED_CLASSES`` must equal ``LISTED``, ``UNSTARTED_AUTO`` or ``AUTO_FAILED``;
    ``test_listing_class_matches_the_listed_and_automatic_rules_row_by_row`` pins it.
    """
    if "list_class" in queryset.query.annotations:
        return queryset
    return queryset.alias(list_class=listing_class())


def _canonical_uuid(raw: Any) -> uuid.UUID | None:
    if not isinstance(raw, str):
        return None
    try:
        parsed = uuid.UUID(raw)
    except ValueError:
        return None
    return parsed if str(parsed) == raw else None


def _pending_compositions(
    queryset: QuerySet[HostedHarnessJob],
) -> QuerySet[HostedHarnessJob]:
    return with_listing_class(queryset).filter(Q(list_class__in=UNSTARTED_AUTO_CLASSES))


def pending_composition_ids(queryset: QuerySet[HostedHarnessJob]) -> list[uuid.UUID]:
    """The compositions the automatic adaptations in ``queryset`` still stand for.

    Over the jobs of one organization and workspace, must equal the rows where
    ``pending_adaptation_parent()`` holds;
    ``test_pending_compositions_match_the_pending_parent_rule`` pins it.
    """
    raw_ids = _pending_compositions(queryset).values_list(
        KT("payload__metadata__adaptation_result__composition_id"), flat=True
    )
    pending = [
        parsed for raw in raw_ids if (parsed := _canonical_uuid(raw)) is not None
    ]
    return list(dict.fromkeys(pending))


def pending_composition_keys(
    queryset: QuerySet[HostedHarnessJob],
) -> set[tuple[uuid.UUID, uuid.UUID | None, uuid.UUID]]:
    """``pending_composition_ids`` across tenants: (organization, workspace, composition).

    Must equal the rows where ``pending_adaptation_parent()`` holds, each with its own
    organization and workspace;
    ``test_pending_compositions_match_the_pending_parent_rule`` pins it.
    """
    keys: set[tuple[uuid.UUID, uuid.UUID | None, uuid.UUID]] = set()
    for organization_id, workspace_id, raw in _pending_compositions(
        queryset
    ).values_list(
        "organization_id",
        "workspace_id",
        KT("payload__metadata__adaptation_result__composition_id"),
    ):
        parsed = _canonical_uuid(raw)
        if parsed is not None:
            keys.add((organization_id, workspace_id, parsed))
    return keys


# A build holds its agent through the version it was made from until its scenarios are submitted
# and it is linked to a test; from then on, through the test. An environment of a deleted test is
# no agent's.
OWNER = Case(
    When(run_test__isnull=True, then=F("agent_version__agent_definition_id")),
    When(run_test__deleted=False, then=F("run_test__agent_definition_id")),
    default=None,
)


def metadata_uuid(path: str) -> Cast:
    # PostgreSQL substring returns NULL on a miss. Never cast unchecked JSON
    # or cast the indexed UUID on the other side of the lookup to text.
    return Cast(
        Func(
            KT(f"payload__metadata__{path}"),
            Value(
                r"^(?:urn:uuid:)?[{]?([0-9a-fA-F]{8}(?:-?[0-9a-fA-F]{4}){3}-?[0-9a-fA-F]{12})[}]?$"
            ),
            function="SUBSTRING",
            output_field=TextField(),
        ),
        UUIDField(),
    )


def workspace_scope(field: Any) -> Coalesce:
    return Coalesce(Cast(field, TextField()), Value(""), output_field=TextField())


AGENT_VERSION_PATHS = (
    "build_agent_version_id",
    "agent_version_id",
    "admitted_agent_version_id",
    "design_review__agent_version_id",
    "adaptation__agent_version_id",
)
UNVERSIONED_BUILD = Q(run_test__isnull=True, agent_version__isnull=True)
LIST_OWNER = Case(
    When(
        run_test__isnull=True,
        then=Coalesce(
            F("agent_version__agent_definition_id"),
            F("list_metadata_agent"),
        ),
    ),
    When(run_test__deleted=False, then=F("run_test__agent_definition_id")),
    default=None,
)


def environment_agent_id(environment_id: Any) -> uuid.UUID | None:
    """The agent ``LIST_OWNER`` names for one environment, deleted or not; when its test is
    deleted, the agent that test was for."""
    return (
        with_metadata_agent(HostedHarnessJob._base_manager.filter(pk=environment_id))
        .annotate(_owner=Coalesce(LIST_OWNER, F("run_test__agent_definition_id")))
        .values_list("_owner", flat=True)
        .first()
    )


def in_scope(workspace: Any) -> Q:
    """The tenant scope a request sees: exactly its workspace, or no workspace when it has none."""
    if workspace is None and withholds_workspace_rows():
        return no_rows_q()
    return Q(workspace__isnull=True) if workspace is None else Q(workspace=workspace)


def owned_by(agent_id: Any) -> Q:
    """The environments that test ``agent_id``: ``OWNER`` as a filter that can use indexes."""
    return Q(run_test__isnull=True, agent_version__agent_definition_id=agent_id) | Q(
        run_test__deleted=False, run_test__agent_definition_id=agent_id
    )


def owned_by_any(agent_ids: Iterable[Any]) -> Q:
    """The environments that test any of ``agent_ids``, as ``owned_by`` reads one."""
    ids = list(agent_ids)
    return Q(run_test__isnull=True, agent_version__agent_definition_id__in=ids) | Q(
        run_test__deleted=False, run_test__agent_definition_id__in=ids
    )


def with_metadata_agent(queryset: _Jobs) -> _Jobs:
    """Alias ``list_metadata_agent``: the agent of the metadata agent version when it is
    live in the build's own organization and workspace, else the metadata agent id."""
    if "list_metadata_agent" in queryset.query.annotations:
        return queryset
    version_agent = AgentVersion._base_manager.alias(
        scope=workspace_scope("agent_definition__workspace_id")
    ).filter(
        pk=OuterRef("list_metadata_version"),
        agent_definition__deleted=False,
        agent_definition__organization_id=OuterRef("organization_id"),
        scope=OuterRef("list_workspace_scope"),
    )
    return queryset.alias(
        list_metadata_version=Coalesce(
            *(metadata_uuid(path) for path in AGENT_VERSION_PATHS)
        ),
        list_workspace_scope=workspace_scope("workspace_id"),
    ).alias(
        list_metadata_agent=Coalesce(
            Subquery(version_agent.values("agent_definition_id")[:1]),
            metadata_uuid("agent_definition_id"),
            output_field=UUIDField(),
        ),
    )


def listed_under_any(queryset: _Jobs, agent_ids: Iterable[Any]) -> _Jobs:
    """The rows of ``queryset`` the list shows under any of ``agent_ids``: ``owned_by_any``,
    and a build with no test and no version whose ``list_metadata_agent`` is a live one of
    them in its own organization and workspace."""
    ids = list(agent_ids)
    if not ids:
        return queryset.none()
    named = AgentDefinition.no_workspace_objects.alias(
        scope=workspace_scope("workspace_id")
    ).filter(
        pk__in=ids,
        pk=OuterRef("list_metadata_agent"),
        deleted=False,
        organization_id=OuterRef("organization_id"),
        scope=OuterRef("list_workspace_scope"),
    )
    return with_metadata_agent(queryset).filter(
        owned_by_any(ids) | (UNVERSIONED_BUILD & Exists(named))
    )


def _unversioned_under_outer_agent() -> Q:
    return UNVERSIONED_BUILD & Q(
        list_metadata_agent=OuterRef("pk"),
        organization_id=OuterRef("organization_id"),
        list_workspace_scope=workspace_scope(OuterRef("workspace_id")),
    )


def listed_under_outer_agent(queryset: _Jobs) -> _Jobs:
    """``listed_under_any`` for the agent row an outer query correlates on."""
    return with_metadata_agent(queryset).filter(
        owned_by(OuterRef("pk")) | _unversioned_under_outer_agent()
    )


def unversioned_under_outer_agent(queryset: _Jobs) -> _Jobs:
    """The builds with no test and no version ``listed_under_outer_agent`` lists."""
    return with_metadata_agent(queryset).filter(_unversioned_under_outer_agent())


def environment_jobs() -> QuerySet[HostedHarnessJob]:
    """Every live environment, adaptations included; no run of one, in any tenant.

    Excludes environments with a deferred delete in flight so a deleted environment
    disappears from listings immediately while sandbox cleanup and billing still
    settle against the underlying ``HostedHarnessJob`` row.
    """
    return HostedHarnessJob.no_workspace_objects.filter(
        environment__isnull=True, deleted=False
    ).exclude(cancel_reason=DELETE_CANCEL_REASON)


def pending_adaptation_parent() -> Exists:
    """Whether this composition is still represented by its automatic adaptation."""
    # A sealed composition replaces its pending entry only after dispatch. During
    # that gap (or a dispatch failure), keep one list entry, not two environments.
    pending_parent = (
        environment_jobs()
        .alias(
            composition_id=KT("payload__metadata__adaptation_result__composition_id"),
            parent_workspace=Coalesce(
                Cast("workspace_id", TextField()), Value(""), output_field=TextField()
            ),
        )
        .filter(
            UNSTARTED_AUTO,
            organization_id=OuterRef("organization_id"),
            composition_id=Cast(OuterRef("id"), TextField()),
            parent_workspace=Coalesce(
                Cast(OuterRef("workspace_id"), TextField()),
                Value(""),
                output_field=TextField(),
            ),
        )
    )
    return Exists(pending_parent)


def listed_environment_jobs() -> QuerySet[HostedHarnessJob]:
    """Jobs eligible for listing and per-environment access; the caller scopes them."""
    return environment_jobs().filter(LISTED)


def deduplicate_environment_rows(
    queryset: QuerySet[HostedHarnessJob],
) -> QuerySet[HostedHarnessJob]:
    """Show one row during automatic preparation; keep compositions addressable by ID."""
    return queryset.alias(
        pending_adaptation_parent=pending_adaptation_parent(),
    ).filter(pending_adaptation_parent=False)


@dataclass(frozen=True, kw_only=True)
class ListedEnvironmentScope:
    candidates: QuerySet[HostedHarnessJob]
    listed: QuerySet[HostedHarnessJob]


def listed_environment_scope(
    organization: "Organization", workspace: "Workspace | None"
) -> ListedEnvironmentScope:
    """What the Environments list shows in one organization and workspace.

    ``listed`` must equal ``deduplicate_environment_rows(listed_environment_jobs())`` in
    that scope; ``test_pending_compositions_match_the_pending_parent_rule`` pins it.
    ``candidates`` also holds the unlisted jobs, for a count that classifies rows itself.
    """
    jobs = with_listing_class(
        environment_jobs().filter(organization=organization).filter(in_scope(workspace))
    )
    pending = pending_composition_ids(jobs)
    candidates = jobs.exclude(id__in=pending) if pending else jobs
    return ListedEnvironmentScope(
        candidates=candidates,
        listed=candidates.filter(Q(list_class__in=LISTED_CLASSES)),
    )


def still_listed_ids(page_ids: list[uuid.UUID]) -> list[uuid.UUID]:
    # A handoff mid-request was already counted, so ``count`` is one above the rows shown.
    composed_since = set(
        pending_composition_ids(
            HostedHarnessJob.no_workspace_objects.filter(id__in=page_ids)
        )
    )
    return [job_id for job_id in page_ids if job_id not in composed_since]
