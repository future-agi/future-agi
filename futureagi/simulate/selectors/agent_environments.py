"""The environments a user sees, and the agent each one tests.

The Environments list, an agent's Environments tab and its count, and the environments a
production change reaches all start from these, so they agree on which builds are an
agent's.
"""

from collections.abc import Iterable
from typing import Any

from django.db.models import (
    Case,
    Exists,
    F,
    Func,
    OuterRef,
    Q,
    QuerySet,
    TextField,
    UUIDField,
    Value,
    When,
)
from django.db.models.fields.json import KT
from django.db.models.functions import Cast, Coalesce
from django.db.models.lookups import Exact

from simulate.models import HostedHarnessJob
from tfc.utils.base_viewset import no_rows_q, withholds_workspace_rows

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
    Q(payload__metadata__adaptation__isnull=True)
    | (
        Q(payload__metadata__adaptation__mode="review")
        & ~Q(state=HostedHarnessJob.State.COMPLETED)
    )
    | UNSTARTED_AUTO
) & Q(payload__metadata__benchmark_job__isnull=True)

_METADATA_AGENT_ID = Cast(
    Func(
        KT("payload__metadata__agent_definition_id"),
        Value(
            r"^(?:urn:uuid:)?[{]?([0-9a-fA-F]{8}(?:-?[0-9a-fA-F]{4}){3}-?[0-9a-fA-F]{12})[}]?$"
        ),
        function="SUBSTRING",
        output_field=TextField(),
    ),
    UUIDField(),
)

# A build holds its agent through the version it was made from (or its metadata
# agent_definition_id when failed/cancelled before a version was attached) until
# its scenarios are submitted and it is linked to a test; from then on, through
# the test. An environment of a deleted test is no agent's.
OWNER = Case(
    When(
        run_test__isnull=True,
        agent_version__isnull=False,
        then=F("agent_version__agent_definition_id"),
    ),
    When(
        run_test__isnull=True,
        agent_version__isnull=True,
        then=_METADATA_AGENT_ID,
    ),
    When(run_test__deleted=False, then=F("run_test__agent_definition_id")),
    default=None,
)


def in_scope(workspace: Any) -> Q:
    """The tenant scope a request sees: exactly its workspace, or no workspace when it has none."""
    if workspace is None and withholds_workspace_rows():
        return no_rows_q()
    return Q(workspace__isnull=True) if workspace is None else Q(workspace=workspace)


def _metadata_owned_by(agent_id: Any) -> Q:
    if isinstance(agent_id, OuterRef):
        return Q(run_test__isnull=True, agent_version__isnull=True) & Q(
            Exact(
                KT("payload__metadata__agent_definition_id"),
                Cast(agent_id, TextField()),
            )
        )
    return Q(
        run_test__isnull=True,
        agent_version__isnull=True,
        payload__metadata__agent_definition_id=str(agent_id),
    )


def owned_by(agent_id: Any) -> Q:
    """The environments that test ``agent_id``: ``OWNER`` as a filter that can use indexes."""
    return (
        Q(run_test__isnull=True, agent_version__agent_definition_id=agent_id)
        | _metadata_owned_by(agent_id)
        | Q(run_test__deleted=False, run_test__agent_definition_id=agent_id)
    )


def owned_by_any(agent_ids: Iterable[Any]) -> Q:
    """The environments that test any of ``agent_ids``, as ``owned_by`` reads one."""
    ids = list(agent_ids)
    str_ids = [str(agent_id) for agent_id in ids]
    return (
        Q(run_test__isnull=True, agent_version__agent_definition_id__in=ids)
        | Q(
            run_test__isnull=True,
            agent_version__isnull=True,
            payload__metadata__agent_definition_id__in=str_ids,
        )
        | Q(run_test__deleted=False, run_test__agent_definition_id__in=ids)
    )


def environment_jobs() -> QuerySet[HostedHarnessJob]:
    """Every live environment, adaptations included; no run of one, in any tenant."""
    return HostedHarnessJob.no_workspace_objects.filter(
        environment__isnull=True, deleted=False
    )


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
