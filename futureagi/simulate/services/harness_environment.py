"""Read model for the environments surface.

An environment is, today, the job that built it: the world itself is a tarball in
object storage addressed only by ``payload.metadata.authoring_object_key``. This
module is the projection of a job into the row the environments list renders, so
the surface can exist before the environment becomes a table of its own.

Everything here is derived from columns and stage outputs already stored. Nothing
new is computed at read time, and no field is invented when its source is absent
-- an absent value is ``None`` rather than a plausible-looking zero.
"""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from functools import cached_property
from typing import TYPE_CHECKING, Any, TypedDict, cast

import structlog
from django.db.models import (
    BooleanField,
    Case,
    Count,
    Exists,
    F,
    Func,
    IntegerField,
    JSONField,
    OuterRef,
    Prefetch,
    Q,
    QuerySet,
    Subquery,
    TextField,
    Value,
    When,
    prefetch_related_objects,
)
from django.db.models.fields.json import KT, KeyTextTransform, KeyTransform
from django.db.models.functions import Cast, Coalesce, Lower, NullIf, Trim
from django.db.models.lookups import Exact
from minio.error import S3Error
from urllib3.exceptions import HTTPError

from simulate.constants.harness_environment import (
    ADAPTATION_APPROVAL_PREFIX,
    AGENT_TYPE_BROWSER,
    AGENT_TYPE_CHAT,
    AGENT_TYPE_COMPUTER,
    AGENT_TYPE_VOICE,
    RUN_KIND_ENVIRONMENT,
    RUN_KIND_SIMULATE,
    STATUS_APPLYING_SOURCES,
    STATUS_AWAITING_APPROVAL,
    STATUS_BUILDING,
    STATUS_COMPLETED,
    STATUS_FAILED,
    STATUS_NEEDS_INPUT,
    STATUS_NEEDS_REVIEW,
    STATUS_READING,
    STATUS_READING_SOURCES,
    STATUS_RUNNING,
    STATUS_SOURCE_FAILED,
    ActorsTab,
)
from simulate.constants.hosted_harness import WORKER_ENFORCEMENT_LABELS
from simulate.models import (
    AgentVersion,
    HarnessEnvironmentVersion,
    HarnessSourceReview,
    HostedHarnessConversation,
    HostedHarnessJob,
    HostedHarnessReceipt,
    HostedHarnessScenario,
    HostedHarnessStageOutput,
    RunTest,
    TestExecution,
)
from simulate.models.harness_versioning import VersionStatus
from simulate.selectors.agent_environments import (
    AGENT_VERSION_PATHS,
    AUTO_FAILED_BIT,
    AUTO_FAILED_CLASSES,
    LISTED_BIT,
    NOT_AUTOMATIC_CLASSES,
    UNSTARTED_AUTO_BIT,
    UNSTARTED_AUTO_CLASSES,
    metadata_uuid,
    with_listing_class,
)
from simulate.selectors.environment_documents import (
    RUN_CONTRACT_VERSION,
    contract_data,
    registration_key,
    row_stage_output,
    version_contract,
)
from simulate.selectors.runs import (
    execution_not_deleted,
    user_environment_runs,
    user_executions,
    user_runs,
)
from simulate.selectors.stage_outputs import stage_output
from simulate.services.browser_sites import needs_browser, needs_computer
from simulate.services.harness_environment_evidence import (
    EnvironmentEvidence,
    _secret_safe,
    environment_detail_v2,
    has_verified_system_prompt,
)
from simulate.services.harness_scenarios import (
    actor_ids_named,
    call_actor_choice_labels,
    call_actor_entries,
)
from simulate.services.run_outcome import outcome_fields, receipt_outcome_counts
from simulate.services.run_reliability_v3 import run_verdict_summaries
from simulate.types import ContractCallActor, ContractWorker, worker_enforcement

if TYPE_CHECKING:
    from simulate.services.harness_actor_rules import ActorRecord, ActorRules
    from simulate.services.scenario_faults import FaultTarget
from simulate.utils.ended_reason import canonical_ended_reasons, ended_reason_groups

logger = structlog.get_logger(__name__)

_TERMINAL_FAILED = frozenset(
    {HostedHarnessJob.State.FAILED, HostedHarnessJob.State.CANCELED}
)

# A run that is winding down, or being cancelled, is still a run from the
# outside; reporting it as "building" would say the environment is not ready.
_RUN_STATES = frozenset(
    {
        HostedHarnessJob.State.RUNNING,
        HostedHarnessJob.State.FINALIZING,
        HostedHarnessJob.State.CLEANING_UP,
    }
)

_KNOWN_STATES = (
    _TERMINAL_FAILED
    | _RUN_STATES
    | {HostedHarnessJob.State.COMPLETED, HostedHarnessJob.State.PARKED}
)

# Transports that carry audio. A source that serves both voice and HTTP lists
# both connectors, and voice wins: the recording is the thing that would be lost
# if the environment were rendered as chat.
_VOICE_CONNECTORS = frozenset({"livekit", "vapi", "retell", "phone"})


@dataclass(frozen=True)
class ListedDocuments:
    contract: dict[str, Any]
    tools_count: int | None
    sub_goals_count: int | None


class TableField(TypedDict):
    name: str
    type: str


class WorldTable(TypedDict):
    name: str
    rows: int
    note: str | None
    fields: list[TableField]


# The authoring snapshots a list row counts from. Prefetched together so a page
# of rows costs one extra query rather than one per row per kind.
_ROW_STAGE_KINDS = ("contract", "sub_goals")


def annotate_for_list(
    queryset: QuerySet[HostedHarnessJob],
) -> QuerySet[HostedHarnessJob]:
    """Annotate an already-scoped job queryset for the list, without N+1 reads.

    Tenancy is the caller's to apply, using the same helper the jobs list uses,
    so an environment can never be visible on one surface and absent from the
    other.
    """
    from simulate.services.harness_designs import annotate_design_phase

    # Count each relation separately. Joining both multiplies scenarios by runs
    # before pagination and forces the paginator to count grouped job rows.
    scenarios = (
        HostedHarnessScenario.no_workspace_objects.filter(
            job_id=OuterRef("pk"), deleted=False
        )
        .order_by()
        .values("job_id")
        .annotate(n=Count("id"))
        .values("n")
    )
    runs = (
        HostedHarnessJob.no_workspace_objects.filter(
            user_runs(),
            execution_not_deleted(),
            environment_id=OuterRef("pk"),
            deleted=False,
        )
        .order_by()
        .values("environment_id")
        .annotate(n=Count("id", distinct=True))
        .values("n")
    )
    sdk_runs = (
        user_executions()
        .filter(
            run_test_id=OuterRef("run_test_id"),
            hosted_harness_job__isnull=True,
        )
        .order_by()
        .values("run_test_id")
        .annotate(n=Count("id", distinct=True))
        .values("n")
    )
    return (
        annotate_design_phase(queryset)
        .annotate(
            registered_scenarios=Coalesce(Subquery(scenarios), 0),
            # Removed rows included: an edit that removed every scenario leaves them.
            scenarios_ever_registered=Exists(
                HostedHarnessScenario.all_objects.filter(job_id=OuterRef("pk"))
            ),
            simulation_run_count=Coalesce(Subquery(runs), 0)
            + Coalesce(Subquery(sdk_runs), 0),
            approval_requested=Exists(
                _asked_to_approve().filter(job_id=OuterRef("pk"))
            ),
            last_execution_id=Subquery(
                user_executions()
                .filter(run_test=OuterRef("run_test"))
                .order_by("-created_at")
                .values("id")[:1]
            ),
        )
        .annotate(
            listed_live_contract=_live_unless(
                Q(Exists(_recorded_output("contract"))),
                _contract_facts(_live_output("contract")),
            ),
            listed_live_sub_goal_names=_live_unless(
                Q(Exists(_recorded_output("sub_goals"))),
                _sub_goal_names(_live_output("sub_goals")),
            ),
        )
        .select_related("agent_version", "environment_version")
        .defer(
            "stage_outputs",
            "failure",
            "capability_snapshot",
            "agent_version__configuration_snapshot",
            "environment_version__diff",
            "environment_version__documents",
            "environment_version__snapshot_diff",
        )
        .prefetch_related(
            Prefetch(
                "normalized_stage_outputs",
                queryset=HostedHarnessStageOutput.no_workspace_objects.filter(
                    kind__in=_ROW_STAGE_KINDS, deleted=False
                )
                .order_by("job_id", "kind", "-created_at", "-id")
                .distinct("job_id", "kind")
                .annotate(
                    listed_contract=_of_kind("contract", _contract_facts(F("data"))),
                    listed_sub_goal_names=_of_kind(
                        "sub_goals", _sub_goal_names(F("data"))
                    ),
                )
                .defer("data"),
                to_attr="row_outputs",
            )
        )
        .order_by("-created_at")
    )


def _recorded_output(kind: str) -> QuerySet[HostedHarnessStageOutput]:
    return HostedHarnessStageOutput.no_workspace_objects.filter(
        job_id=OuterRef("pk"), kind=kind, deleted=False
    )


def _live_unless(recorded: Q, live: Func) -> Case:
    return Case(
        When(recorded, then=Value(None, output_field=JSONField())),
        default=live,
        output_field=JSONField(),
    )


def _of_kind(kind: str, facts: Func) -> Case:
    return Case(
        When(kind=kind, then=facts),
        default=Value(None, output_field=JSONField()),
        output_field=JSONField(),
    )


def _version_contract(documents: Any) -> Func:
    return Func(
        documents,
        template=(
            "(SELECT CASE WHEN picked.docs -> 'run_contract_version' = "
            f"'{json.dumps(RUN_CONTRACT_VERSION)}'::jsonb "
            "THEN COALESCE(picked.docs -> 'run_contract', picked.docs -> 'contract') "
            "ELSE picked.docs -> 'contract' END "
            "FROM (SELECT jsonb_object_agg(entry ->> 'key', entry -> 'value') AS docs "
            "FROM jsonb_path_query((%(expressions)s), 'strict $.keyvalue() ? "
            '(@.key == "run_contract_version" || @.key == "run_contract" '
            "|| @.key == \"contract\")', '{}', true) AS entry) AS picked)"
        ),
        output_field=JSONField(),
    )


def _non_empty_object(document: Any) -> Func:
    return Func(
        document,
        template=(
            "(SELECT jsonb_typeof(doc) = 'object' AND doc <> '{}'::jsonb "
            "FROM (SELECT (%(expressions)s) AS doc OFFSET 0) AS version)"
        ),
        output_field=BooleanField(),
    )


def _contract_facts(document: Any) -> Func:
    return Func(
        document,
        template=(
            "(SELECT CASE WHEN jsonb_typeof(doc) = 'object' "
            "THEN jsonb_build_object("
            "'one_liner', doc -> 'one_liner', "
            "'modality', doc -> 'modality', "
            "'environment_needs', doc -> 'environment_needs', "
            "'tools', CASE WHEN jsonb_typeof(doc -> 'tools') = 'array' "
            "THEN jsonb_array_length(doc -> 'tools') END, "
            "'empty', doc = '{}'::jsonb"
            ") END "
            "FROM (SELECT (%(expressions)s) AS doc OFFSET 0) AS contract)"
        ),
        output_field=JSONField(),
    )


def _live_output(kind: str) -> Func:
    return Func(
        F("stage_outputs"),
        Func(
            template="'strict $[*] ? (@.kind == $kind).data'::jsonpath",
            output_field=TextField(),
        ),
        Func(
            Cast(Value(kind), TextField()),
            template="jsonb_build_object('kind', %(expressions)s)",
            output_field=JSONField(),
        ),
        Value(True),
        function="jsonb_path_query_first",
        output_field=JSONField(),
    )


def _sub_goal_names(catalogue: Func | F) -> Func:
    return Func(
        catalogue,
        template=(
            "(SELECT CASE WHEN jsonb_typeof(goals) = 'array' "
            "THEN COALESCE((SELECT jsonb_agg(entry -> 'name') "
            "FROM jsonb_array_elements(goals) AS entry "
            "WHERE jsonb_typeof(entry) = 'object'), '[]'::jsonb) END "
            "FROM (SELECT (%(expressions)s) -> 'sub_goals' AS goals OFFSET 0) AS catalogue)"
        ),
        output_field=JSONField(),
    )


def filter_for_list(
    queryset: QuerySet[HostedHarnessJob],
    *,
    search: str | None = None,
    search_agent_name: bool = True,
    status: str | None = None,
    agent_type: str | None = None,
    predicates: EnvironmentStatusPredicates | None = None,
) -> QuerySet[HostedHarnessJob]:
    term = (search or "").strip()
    if term:
        matches = Q(list_name__icontains=term) | Q(list_repository__icontains=term)
        if search_agent_name:
            queryset = _with_list_agent_name(queryset)
            matches |= Q(list_agent_name__icontains=term)
        try:
            matches |= Q(pk=uuid.UUID(term))
        except ValueError:
            pass  # A name or repository, not an exact environment ID.
        queryset = queryset.annotate(
            list_name=Coalesce(
                _blank_as_null("name"),
                _blank_as_null(KT("payload__metadata__agent_name")),
                _blank_as_null(KT("payload__metadata__name")),
                _blank_as_null(KT("payload__source__repository")),
                output_field=TextField(),
            ),
            list_repository=KT("payload__source__repository"),
        ).filter(matches)
    if status:
        queryset = with_listing_class(queryset).filter(_status_q(status, predicates))
    if agent_type:
        # ``list_agent_type`` is the annotation ``_with_agent_type`` adds; a Q, as for
        # ``list_name`` above, since its declared return type does not carry it.
        queryset = _with_agent_type(queryset).filter(Q(list_agent_type=agent_type))
    return queryset


def _strip_lower(expression: Any) -> Lower:
    return Lower(
        Func(
            expression,
            Value(r"^\s+|\s+$"),
            Value(""),
            Value("g"),
            function="REGEXP_REPLACE",
            output_field=TextField(),
        )
    )


def _has_version_contract_q() -> Q:
    """Whether ``version_contract`` is a non-empty JSON object."""
    return (
        Q(version_contract__isnull=False)
        & Q(version_contract__contains={})
        & ~Q(version_contract={})
    )


def _with_agent_type(
    queryset: QuerySet[HostedHarnessJob],
) -> QuerySet[HostedHarnessJob]:
    """Project the same nullable type as ``agent_type`` without fetching documents."""
    if "version_contract" not in queryset.query.annotations:
        queryset = with_version_contract(queryset)
    latest_contract = HostedHarnessStageOutput.no_workspace_objects.filter(
        job=OuterRef("pk"), kind="contract", deleted=False
    ).order_by("-created_at", "-id")
    return queryset.alias(
        list_design_modality=KT("payload__metadata__design__modality"),
        list_connector=Coalesce(
            _strip_lower(KT("payload__agent__connector")),
            Value(""),
            output_field=TextField(),
        ),
        list_version_modality=_strip_lower(KT("version_contract__modality")),
        list_snapshot_contract=Subquery(
            latest_contract.values("data")[:1], output_field=JSONField()
        ),
        list_snapshot_modality=Subquery(
            latest_contract.annotate(
                modality=_strip_lower(KT("data__modality"))
            ).values("modality")[:1],
            output_field=TextField(),
        ),
        list_legacy_modality=_strip_lower(
            KeyTextTransform("modality", _live_output("contract"))
        ),
    ).annotate(
        list_agent_type=Case(
            When(
                list_design_modality__in=(AGENT_TYPE_CHAT, AGENT_TYPE_VOICE),
                then=F("list_design_modality"),
            ),
            # Any design object, even an empty one, owns its modality.
            When(payload__metadata__design__contains={}, then=Value(None)),
            When(Q(list_connector__in=_VOICE_CONNECTORS), then=Value(AGENT_TYPE_VOICE)),
            When(_payload_desktop_q(), then=Value(AGENT_TYPE_COMPUTER)),
            When(_payload_browser_q(), then=Value(AGENT_TYPE_BROWSER)),
            When(_contract_voice_q(), then=Value(AGENT_TYPE_VOICE)),
            When(_contract_computer_q(), then=Value(AGENT_TYPE_COMPUTER)),
            When(_contract_browser_q(), then=Value(AGENT_TYPE_BROWSER)),
            default=Value(AGENT_TYPE_CHAT),
            output_field=TextField(),
        )
    )


def _blank_as_null(expression: Any) -> NullIf:
    return NullIf(Trim(expression), Value(""))


def listed_status_counts(
    queryset: QuerySet[HostedHarnessJob],
    *,
    predicates: EnvironmentStatusPredicates | None = None,
) -> tuple[dict[str, int], int]:
    """Count list statuses, including automatic jobs waiting for dispatch, and their total."""
    from simulate.services.harness_build_checkpoint import AWAITING_USER_INPUT_STAGE

    classified = with_listing_class(queryset)
    parked = HostedHarnessJob.State.PARKED
    by_state: dict[str, int] = {}
    automatic_failed = 0
    automatic_building = 0
    parked_awaiting_input = 0
    total = 0
    state_rows = (
        classified.order_by()
        .values("state", list_code=F("list_class"))
        .annotate(
            rows=Count("id"),
            awaiting_input=Count(
                "id", filter=Q(current_stage=AWAITING_USER_INPUT_STAGE)
            ),
        )
    )
    for row in state_rows:
        code = row["list_code"]
        if not code & LISTED_BIT:
            continue
        total += row["rows"]
        if row["state"] == parked:
            parked_awaiting_input += row["awaiting_input"]
        if code & UNSTARTED_AUTO_BIT:
            if code & AUTO_FAILED_BIT:
                automatic_failed += row["rows"]
            else:
                automatic_building += row["rows"]
        else:
            by_state[row["state"]] = by_state.get(row["state"], 0) + row["rows"]
    completed = by_state.get(HostedHarnessJob.State.COMPLETED, 0)
    failed = (
        sum(by_state.get(state, 0) for state in _TERMINAL_FAILED) + automatic_failed
    )
    running = sum(by_state.get(state, 0) for state in _RUN_STATES)
    parked_count = by_state.get(parked, 0)
    needs_input_count = parked_awaiting_input if parked_count else 0
    parked_approval_count = max(0, parked_count - needs_input_count)
    counts = {
        STATUS_READING: 0,
        STATUS_READING_SOURCES: 0,
        STATUS_APPLYING_SOURCES: 0,
        STATUS_SOURCE_FAILED: 0,
        STATUS_NEEDS_REVIEW: 0,
        STATUS_AWAITING_APPROVAL: parked_approval_count,
        STATUS_NEEDS_INPUT: needs_input_count,
        STATUS_RUNNING: running,
        STATUS_COMPLETED: completed,
        STATUS_FAILED: failed,
        STATUS_BUILDING: automatic_building,
    }
    in_flight_states = [
        state for state, rows in by_state.items() if rows and state not in _KNOWN_STATES
    ]
    if not in_flight_states:
        return counts, total

    normal_classes = tuple(code for code in NOT_AUTOMATIC_CLASSES if code & LISTED_BIT)
    rows = (
        classified.filter(Q(list_class__in=normal_classes), state__in=in_flight_states)
        .order_by()
        .values(list_status=(predicates or EnvironmentStatusPredicates()).in_flight)
        .annotate(total=Count("id"))
    )
    for row in rows:
        counts[row["list_status"]] += row["total"]
    return counts, total


def _asked_to_approve() -> QuerySet[HostedHarnessConversation]:
    """Conversations whose open question is the adaptation's approval: the mapping has been
    checked on every case and the person is asked whether to build it."""
    return HostedHarnessConversation.no_workspace_objects.filter(
        blocking_input__prompt__startswith=ADAPTATION_APPROVAL_PREFIX
    )


_SOURCE_REVIEW_OWNERS = (
    HarnessSourceReview.Owner.BUILD_JOB,
    HarnessSourceReview.Owner.DESIGN,
)


class _Unset:
    pass


_UNSET = _Unset()


def _active_source_review_in(state: str) -> QuerySet[HarnessSourceReview]:
    """The outer job's active build/design source review when it is in ``state``.

    Matches ``payload.metadata.source_review_id`` when present so an older superseded
    review row cannot shadow the current one.
    """
    ref_id = NullIf(
        KeyTextTransform(
            "source_review_id", KeyTransform("metadata", OuterRef("payload"))
        ),
        Value(""),
    )
    return HarnessSourceReview.objects.annotate(pk_text=Cast("pk", TextField())).filter(
        owner_id=OuterRef("pk"),
        owner_kind__in=_SOURCE_REVIEW_OWNERS,
        state=state,
        pk_text=Coalesce(ref_id, F("pk_text")),
    )


def _preview_sources_len() -> Func:
    return Func(
        F("preview"),
        template=(
            "(CASE WHEN jsonb_typeof((%(expressions)s) -> 'sources') = 'array' "
            "THEN jsonb_array_length((%(expressions)s) -> 'sources') ELSE 0 END)"
        ),
        output_field=IntegerField(),
    )


def _has_failed_blocking_diagnostic() -> Func:
    from simulate.services.harness_source_preview import REPAIRABLE_DIAGNOSTIC_CODES

    repairable_sql = ", ".join(
        f"'{code}'" for code in sorted(REPAIRABLE_DIAGNOSTIC_CODES)
    )
    return Func(
        F("preview"),
        template=(
            "(CASE WHEN jsonb_typeof((%(expressions)s) -> 'diagnostics') = 'array' "
            "THEN EXISTS ("
            "SELECT 1 FROM jsonb_array_elements((%(expressions)s) -> 'diagnostics') AS d "
            "WHERE jsonb_typeof(d) = 'object' "
            "AND d ->> 'severity' = 'blocking' "
            "AND COALESCE(d ->> 'code', '') <> '' "
            f"AND (d ->> 'code') NOT IN ({repairable_sql})"
            ") ELSE FALSE END)"
        ),
        output_field=BooleanField(),
    )


def _has_any_blocking_diagnostic() -> Func:
    return Func(
        F("preview"),
        template=(
            "(CASE WHEN jsonb_typeof((%(expressions)s) -> 'diagnostics') = 'array' "
            "THEN EXISTS ("
            "SELECT 1 FROM jsonb_array_elements((%(expressions)s) -> 'diagnostics') AS d "
            "WHERE jsonb_typeof(d) = 'object' "
            "AND d ->> 'severity' = 'blocking' "
            "AND COALESCE(d ->> 'code', '') <> ''"
            ") ELSE FALSE END)"
        ),
        output_field=BooleanField(),
    )


def _sources_reading() -> QuerySet[HarnessSourceReview]:
    """A build's or design's picked sources still in ``reading`` (initial read or applying)."""
    return _active_source_review_in(HarnessSourceReview.State.READING)


def _sources_applying() -> QuerySet[HarnessSourceReview]:
    """A build's or design's picked sources applying user changes (reprepare)."""
    return (
        _active_source_review_in(HarnessSourceReview.State.READING)
        .annotate(_sources_len=_preview_sources_len())
        .filter(~Q(draft_digest="") | Q(_sources_len__gt=0))
    )


def _sources_reading_only() -> QuerySet[HarnessSourceReview]:
    """A build's or design's picked sources on initial read or retry (no prior preview)."""
    return (
        _active_source_review_in(HarnessSourceReview.State.READING)
        .annotate(_sources_len=_preview_sources_len())
        .filter(Q(draft_digest=""), Q(_sources_len=0))
    )


def _sources_needs_repair() -> QuerySet[HarnessSourceReview]:
    """A build's or design's picked sources that failed to read or need repair choices."""
    return _active_source_review_in(HarnessSourceReview.State.NEEDS_REPAIR)


def _sources_failed() -> QuerySet[HarnessSourceReview]:
    """A build's or design's picked sources that failed to read (unrepairable)."""
    return (
        _active_source_review_in(HarnessSourceReview.State.NEEDS_REPAIR)
        .annotate(
            _has_failed_diag=_has_failed_blocking_diagnostic(),
            _has_blocking_diag=_has_any_blocking_diagnostic(),
        )
        .filter(
            Q(_has_failed_diag=True)
            | (Q(_has_blocking_diag=False) & Q(draft_digest=""))
        )
    )


def _sources_needs_review() -> QuerySet[HarnessSourceReview]:
    """A build's or design's picked sources waiting on actionable repair choices."""
    return (
        _active_source_review_in(HarnessSourceReview.State.NEEDS_REPAIR)
        .annotate(
            _has_failed_diag=_has_failed_blocking_diagnostic(),
            _has_blocking_diag=_has_any_blocking_diagnostic(),
        )
        .filter(
            Q(_has_failed_diag=False)
            & (Q(_has_blocking_diag=True) | ~Q(draft_digest=""))
        )
    )


def _sources_accepting() -> QuerySet[HarnessSourceReview]:
    """A build's or design's picked sources currently being applied after approval."""
    return _active_source_review_in(HarnessSourceReview.State.ACCEPTING)


def _waiting_source_review_q() -> Q:
    """Jobs paused at a design-review or source-review gate where a source review applies."""
    from simulate.services.harness_design_review import AWAITING_STAGE
    from simulate.services.harness_designs import AWAITING_REVIEW

    return Q(current_stage__in=(AWAITING_STAGE, AWAITING_REVIEW))


def _job_waits_on_source_review(job: HostedHarnessJob) -> bool:
    from simulate.services.harness_design_review import AWAITING_STAGE
    from simulate.services.harness_designs import AWAITING_REVIEW

    if job.state in _KNOWN_STATES:
        return False
    return job.current_stage in (AWAITING_STAGE, AWAITING_REVIEW)


def _active_source_review(job: HostedHarnessJob) -> HarnessSourceReview | None:
    """Return the active build/design source review gating ``job``, if any."""
    if not _job_waits_on_source_review(job):
        return None
    metadata = (job.payload or {}).get("metadata") or {}
    review_id = _parse_uuid(metadata.get("source_review_id"))
    qs = HarnessSourceReview.objects.filter(
        owner_id=job.pk,
        owner_kind__in=_SOURCE_REVIEW_OWNERS,
    ).only("id", "state", "draft_digest", "preview")
    if review_id is not None:
        return qs.filter(pk=review_id).first()
    return qs.filter(
        state__in=(
            HarnessSourceReview.State.READING,
            HarnessSourceReview.State.NEEDS_REPAIR,
            HarnessSourceReview.State.ACCEPTING,
        )
    ).first()


def _resolved_source_review(
    job: HostedHarnessJob,
    source_review: HarnessSourceReview | None | _Unset = _UNSET,
) -> HarnessSourceReview | None:
    if not _job_waits_on_source_review(job):
        return None
    if not isinstance(source_review, _Unset):
        return source_review
    return _active_source_review(job)


def _active_source_reviews_by_job(
    jobs: Sequence[HostedHarnessJob],
) -> dict[uuid.UUID, HarnessSourceReview]:
    candidates = [job for job in jobs if _job_waits_on_source_review(job)]
    if not candidates:
        return {}
    expected_ids = {
        job.id: _parse_uuid(
            ((job.payload or {}).get("metadata") or {}).get("source_review_id")
        )
        for job in candidates
    }
    rows = HarnessSourceReview.objects.filter(
        owner_id__in=list(expected_ids),
        owner_kind__in=_SOURCE_REVIEW_OWNERS,
    ).only("id", "owner_id", "state", "draft_digest", "preview")
    by_job: dict[uuid.UUID, HarnessSourceReview] = {}
    for row in rows:
        wanted = expected_ids.get(row.owner_id)
        if wanted is not None:
            if row.id == wanted:
                by_job[row.owner_id] = row
        elif row.state in (
            HarnessSourceReview.State.READING,
            HarnessSourceReview.State.NEEDS_REPAIR,
            HarnessSourceReview.State.ACCEPTING,
        ):
            by_job.setdefault(row.owner_id, row)
    return by_job


def _source_review_status_for_job(
    job: HostedHarnessJob,
    *,
    sources_reading: bool | None = None,
    source_review: HarnessSourceReview | None | _Unset = _UNSET,
) -> str | None:
    """First-class status for an open source review blocking ``job``, else ``None``."""
    from simulate.services.harness_source_preview import source_review_status

    if not _job_waits_on_source_review(job):
        return None
    if not isinstance(source_review, _Unset):
        if source_review is None:
            return None
        return source_review_status(
            source_review.state, source_review.preview, source_review.draft_digest
        )
    if sources_reading is not None:
        return STATUS_READING_SOURCES if sources_reading else None
    review = _active_source_review(job)
    if review is None:
        return None
    return source_review_status(review.state, review.preview, review.draft_digest)


def _sources_are_accepting(
    job: HostedHarnessJob,
    *,
    source_review: HarnessSourceReview | None | _Unset = _UNSET,
) -> bool:
    from simulate.services.harness_designs import AWAITING_REVIEW

    if job.current_stage != AWAITING_REVIEW or not _job_waits_on_source_review(job):
        return False
    if not isinstance(source_review, _Unset):
        return (
            source_review is not None
            and source_review.state == HarnessSourceReview.State.ACCEPTING
        )
    review = _active_source_review(job)
    return review is not None and review.state == HarnessSourceReview.State.ACCEPTING


def row_stage_for(
    job: HostedHarnessJob,
    *,
    source_review: HarnessSourceReview | None | _Unset = _UNSET,
) -> str:
    """The stage reported on an environment row/overview, reflecting open source-review blockers."""
    from simulate.services.harness_design_review import READING, stored_review
    from simulate.services.harness_source_preview import source_review_stage

    if (stored_review(job) or {}).get("status") == READING:
        return job.current_stage
    review = _resolved_source_review(job, source_review)
    if review is not None:
        if gated := source_review_stage(
            review.state, review.preview, review.draft_digest
        ):
            return gated
    return job.current_stage


def job_stage_for(
    job: HostedHarnessJob,
    *,
    source_review: HarnessSourceReview | None | _Unset = _UNSET,
) -> str:
    """The stage reported on ``serialize_job``, matching ``design_phase`` and open source blockers."""
    from simulate.services.harness_design_review import READING, stored_review
    from simulate.services.harness_designs import design_phase
    from simulate.services.harness_source_preview import source_review_stage

    if (stored_review(job) or {}).get("status") == READING:
        return job.current_stage
    review = _resolved_source_review(job, source_review)
    if review is not None:
        if gated := source_review_stage(
            review.state, review.preview, review.draft_digest
        ):
            return gated
    phase = design_phase(job, source_review=review)
    if phase:
        return phase
    return job.current_stage


class EnvironmentStatusPredicates:
    """Share expressions across filtering, page annotations and counts per request."""

    @cached_property
    def sources(self) -> dict[str, Exists]:
        return {
            "sources_reading": Exists(_sources_reading_only()),
            "sources_applying": Exists(_sources_applying()),
            "sources_failed": Exists(_sources_failed()),
            "sources_needs_review": Exists(_sources_needs_review()),
            "sources_accepting": Exists(_sources_accepting()),
        }

    @cached_property
    def in_flight(self) -> Case:
        from simulate.services.harness_design_review import (
            APPROVED,
            AWAITING_STAGE,
            READING,
        )
        from simulate.services.harness_designs import (
            AWAITING_REVIEW,
            DESIGN_JOBS,
            PENDING_DISPATCH,
            _proposals,
        )

        awaiting = Q(
            Exists(_asked_to_approve().filter(job_id=OuterRef("pk"))),
            payload__metadata__adaptation__mode="review",
        )
        design_asks = (
            DESIGN_JOBS
            & Exists(_proposals(OuterRef("pk")))
            & ~Q(current_stage__in=(PENDING_DISPATCH, AWAITING_REVIEW))
        )
        waiting = _waiting_source_review_q()
        # First match wins. A missing design status must not suppress approval.
        return Case(
            When(awaiting | design_asks, then=Value(STATUS_AWAITING_APPROVAL)),
            When(
                payload__metadata__design_review__status=READING,
                then=Value(STATUS_READING),
            ),
            When(
                waiting & self.sources["sources_applying"],
                then=Value(STATUS_APPLYING_SOURCES),
            ),
            When(
                waiting & self.sources["sources_reading"],
                then=Value(STATUS_READING_SOURCES),
            ),
            When(
                waiting & self.sources["sources_failed"],
                then=Value(STATUS_SOURCE_FAILED),
            ),
            When(
                waiting & self.sources["sources_needs_review"],
                then=Value(STATUS_NEEDS_REVIEW),
            ),
            When(current_stage=AWAITING_STAGE, then=Value(STATUS_AWAITING_APPROVAL)),
            When(
                payload__metadata__design_review__status=APPROVED,
                then=Value(STATUS_BUILDING),
            ),
            When(
                Q(current_stage=AWAITING_REVIEW) & ~self.sources["sources_accepting"],
                then=Value(STATUS_AWAITING_APPROVAL),
            ),
            default=Value(STATUS_BUILDING),
        )


def _status_q(
    status: str,
    predicates: EnvironmentStatusPredicates | None = None,
) -> Q:
    automatic = Q(list_class__in=UNSTARTED_AUTO_CLASSES)
    failed = Q(list_class__in=AUTO_FAILED_CLASSES)
    normal = ~automatic & _normal_status_q(status, predicates)
    if status == STATUS_BUILDING:
        return normal | (automatic & ~failed)
    if status == STATUS_FAILED:
        return normal | failed
    return normal


def _normal_status_q(status: str, predicates: EnvironmentStatusPredicates | None) -> Q:
    from simulate.services.harness_build_checkpoint import AWAITING_USER_INPUT_STAGE

    parked = HostedHarnessJob.State.PARKED
    if status == STATUS_NEEDS_INPUT:
        return Q(state=parked, current_stage=AWAITING_USER_INPUT_STAGE)
    if status == STATUS_COMPLETED:
        return Q(state=HostedHarnessJob.State.COMPLETED)
    if status == STATUS_FAILED:
        return Q(state__in=_TERMINAL_FAILED)
    if status == STATUS_RUNNING:
        return Q(state__in=_RUN_STATES)
    classification = (predicates or EnvironmentStatusPredicates()).in_flight
    matches = ~Q(state__in=_KNOWN_STATES) & Q(Exact(classification, Value(status)))
    if status == STATUS_AWAITING_APPROVAL:
        return (Q(state=parked) & ~Q(current_stage=AWAITING_USER_INPUT_STAGE)) | matches
    return matches


def _contract_voice_q() -> Q:
    snapshot_says_voice = (
        Q(list_snapshot_contract__isnull=False)
        & Q(list_snapshot_modality=AGENT_TYPE_VOICE)
    ) | (
        Q(list_snapshot_contract__isnull=True)
        & Q(list_legacy_modality=AGENT_TYPE_VOICE)
    )
    has_version_contract = _has_version_contract_q()
    contract_says_voice = (
        has_version_contract & Q(list_version_modality=AGENT_TYPE_VOICE)
    ) | (~has_version_contract & snapshot_says_voice)
    return Q(list_connector__in=("", "auto")) & contract_says_voice


# How the contract says an agent needs a browser or desktop/computer-use environment.
_NEEDS_BROWSER = {"environment_needs": ["browser"]}
_NEEDS_DESKTOP = {"environment_needs": ["desktop"]}
_NEEDS_COMPUTER = {"environment_needs": ["computer"]}


def _contract_contains_q(need: dict[str, Any]) -> Q:
    """Whether the contract a row reports contains ``need``, read from the same contract ``_contract_voice_q`` reads."""
    snapshot_matches = (
        Q(list_snapshot_contract__isnull=False)
        & Q(list_snapshot_contract__contains=need)
    ) | (
        Q(list_snapshot_contract__isnull=True)
        & Q(stage_outputs__contains=[{"kind": "contract", "data": need}])
    )
    has_version_contract = _has_version_contract_q()
    return (has_version_contract & Q(version_contract__contains=need)) | (
        ~has_version_contract & snapshot_matches
    )


def _payload_has_desktop(payload: dict[str, Any] | None) -> bool:
    from simulate.services.browser_surface import detect_surface_kind

    return detect_surface_kind(payload, is_payload=True) == "desktop"


def _payload_has_browser(payload: dict[str, Any] | None) -> bool:
    from simulate.services.browser_surface import detect_surface_kind

    return detect_surface_kind(payload, is_payload=True) == "browser"


def _payload_browser_q() -> Q:
    """Whether the surface payload settings say a row needs a browser."""
    return (
        Q(payload__metadata__surface_works_by="page")
        | Q(payload__metadata__browser_local_world=True)
        | (
            Q(payload__metadata__browser_allowed_sites__isnull=False)
            & ~Q(payload__metadata__browser_allowed_sites=[])
        )
        | (
            Q(payload__metadata__simulated_sites__isnull=False)
            & ~Q(payload__metadata__simulated_sites=[])
        )
        | (
            Q(payload__browser__allowed_sites__isnull=False)
            & ~Q(payload__browser__allowed_sites=[])
        )
    )


def _contract_browser_q() -> Q:
    """Whether the contract says a row needs a browser."""
    return _contract_contains_q(_NEEDS_BROWSER)


def _payload_desktop_q() -> Q:
    """Whether the surface payload settings say a row needs a desktop environment."""
    return Q(payload__metadata__surface_works_by="screen") | (
        Q(payload__metadata__desktop_environment__isnull=False)
        & ~Q(payload__metadata__desktop_environment=False)
        & ~Q(payload__metadata__desktop_environment={})
        & ~Q(payload__metadata__desktop_environment__contains={"enabled": False})
    )


def _contract_computer_q() -> Q:
    """Whether the contract says a row needs a desktop / computer-use environment."""
    return _contract_contains_q(_NEEDS_DESKTOP) | _contract_contains_q(_NEEDS_COMPUTER)


def with_version_contract(
    queryset: QuerySet[HostedHarnessJob],
) -> QuerySet[HostedHarnessJob]:
    """The list's jobs with the contract each default version records it runs with, read in the same query. Only
    the list reads it: every other read of a job never touches a version's documents."""
    qs = queryset.alias(
        version_contract=Case(
            # A run contract only this revision of the reading recorded, as every other reader takes it.
            When(
                environment_version__documents__run_contract_version=RUN_CONTRACT_VERSION,
                then=Coalesce(
                    KeyTransform("run_contract", "environment_version__documents"),
                    KeyTransform("contract", "environment_version__documents"),
                    output_field=JSONField(),
                ),
            ),
            default=KeyTransform("contract", "environment_version__documents"),
            output_field=JSONField(),
        )
    ).annotate(
        listed_version_contract=_contract_facts(
            _version_contract(F("environment_version__documents"))
        ),
    )
    if "listed_live_contract" in qs.query.annotations:
        qs = qs.annotate(
            listed_live_contract=_live_unless(
                Q(Exists(_recorded_output("contract")))
                | Q(
                    _non_empty_object(
                        _version_contract(F("environment_version__documents"))
                    )
                ),
                _contract_facts(_live_output("contract")),
            )
        )
    return qs


def _listed_version_facts(job: HostedHarnessJob) -> dict[str, Any] | None:
    facts = getattr(job, "listed_version_contract", None)
    if not isinstance(facts, dict) or facts.get("empty", True):
        return None
    return facts


def _listed_version_contract(job: HostedHarnessJob) -> dict[str, Any] | None:
    facts = _listed_version_facts(job)
    if facts is None:
        return None
    return {
        "one_liner": facts.get("one_liner"),
        "modality": facts.get("modality"),
        "environment_needs": facts.get("environment_needs"),
    }


def _listed_contract(job: HostedHarnessJob) -> dict[str, Any]:
    """The contract ``with_version_contract`` read for ``job``, else the one it records."""
    listed = _listed_version_contract(job)
    return listed if listed is not None else contract_data(job)


def _row_output(job: HostedHarnessJob, kind: str) -> HostedHarnessStageOutput | None:
    outputs: list[HostedHarnessStageOutput] = getattr(job, "row_outputs", None) or []
    for output in outputs:
        if output.kind == kind:
            return output
    return None


def _named_count(names: Any) -> int | None:
    return sum(1 for name in names if name) if isinstance(names, list) else None


def _listed_documents(job: HostedHarnessJob) -> ListedDocuments:
    version_facts = _listed_version_facts(job)
    if version_facts is not None:
        contract = {
            "one_liner": version_facts.get("one_liner"),
            "modality": version_facts.get("modality"),
            "environment_needs": version_facts.get("environment_needs"),
        }
        tools = version_facts.get("tools")
    elif hasattr(job, "listed_live_contract"):
        output = _row_output(job, "contract")
        facts = (
            getattr(output, "listed_contract", None)
            if output is not None
            else getattr(job, "listed_live_contract", None)
        )
        if isinstance(facts, dict):
            contract = {
                "one_liner": facts.get("one_liner"),
                "modality": facts.get("modality"),
                "environment_needs": facts.get("environment_needs"),
            }
            tools = facts.get("tools")
        else:
            contract, tools = {}, None
    else:
        contract = contract_data(job)
        tools = _tools_count(contract)
    if hasattr(job, "listed_live_sub_goal_names"):
        sub_goals = _row_output(job, "sub_goals")
        sub_goals_count = _named_count(
            getattr(sub_goals, "listed_sub_goal_names", None)
            if sub_goals is not None
            else getattr(job, "listed_live_sub_goal_names", None)
        )
    else:
        sub_goals_count = _sub_goals_count(row_stage_output(job, "sub_goals"))
    return ListedDocuments(
        contract=contract, tools_count=tools, sub_goals_count=sub_goals_count
    )


def environment_menu(queryset: QuerySet[HostedHarnessJob]) -> list[dict[str, Any]]:
    """What a menu of environments shows of each job in ``queryset``, in its order: the
    list row's id, name and agent type. One query of a few keys: a job's payload and
    build snapshots can be large, and a menu lists every environment."""
    rows = (
        _with_agent_type(queryset)
        .annotate(
            ref_agent_name=KT("payload__metadata__agent_name"),
            ref_name=KT("payload__metadata__name"),
            ref_repository=KT("payload__source__repository"),
        )
        .values_list(
            "id",
            "name",
            "ref_agent_name",
            "ref_name",
            "ref_repository",
            "list_agent_type",
        )
    )
    return [
        {
            "id": str(job_id),
            "name": _environment_name(job_id, name, agent_name, meta_name, repository),
            "agent_type": row_type,
        }
        for job_id, name, agent_name, meta_name, repository, row_type in rows
    ]


def environment_row(
    job: HostedHarnessJob,
    contract: dict[str, Any] | None = None,
    *,
    registered_scenarios: int | None = None,
    scenarios_ever_registered: bool | None = None,
    runs_count: int | None = None,
    sources_reading: bool | None = None,
    source_review: HarnessSourceReview | None | _Unset = _UNSET,
    agent_source: dict[str, Any] | None = None,
    agent_versions: Mapping[Any, Any] | None = None,
    superseded_ids: set[uuid.UUID] | None = None,
) -> dict[str, Any]:
    """One list row. Safe to call on a job that has never finished building. ``contract``: the one the default
    version runs with, when the caller has it; a listed row reads the one its version records."""
    from simulate.services.harness_agent_versions import environment_policy
    from simulate.services.hosted_harness import environment_agent_versions
    from simulate.services.public_benchmarks import (
        benchmark_release_metadata,
        benchmark_upstream_update,
    )

    if contract is None:
        listed = _listed_documents(job)
    else:
        listed = ListedDocuments(
            contract=contract,
            tools_count=_tools_count(contract),
            sub_goals_count=_sub_goals_count(row_stage_output(job, "sub_goals")),
        )
    contract = listed.contract
    one_liner = _secret_safe(contract.get("one_liner"), key="one_liner")
    if runs_count is None:
        runs_count = getattr(job, "simulation_run_count", None)
    if runs_count is None:
        runs_count = user_environment_runs(job).count()
        if job.run_test_id is not None:
            runs_count += (
                user_executions()
                .filter(
                    run_test_id=job.run_test_id,
                    hosted_harness_job__isnull=True,
                )
                .count()
            )
    if agent_versions is None:
        agent_versions = environment_agent_versions([job])
    active_review: HarnessSourceReview | None | _Unset = (
        _resolved_source_review(job, source_review)
        if not isinstance(source_review, _Unset) or sources_reading is None
        else _UNSET
    )
    return {
        "id": str(job.id),
        "name": environment_name(job),
        "description": _description({"one_liner": one_liner}),
        "domain": _domain(job),
        "source_kind": _source_kind(job),
        "agent_type": agent_type(job, contract),
        "status": status_for(
            job, sources_reading=sources_reading, source_review=active_review
        ),
        "stage": row_stage_for(job, source_review=active_review),
        "scenario_count": scenario_count(
            job, registered_scenarios, ever_registered=scenarios_ever_registered
        ),
        "sub_goals_count": listed.sub_goals_count,
        "tools_count": listed.tools_count,
        "runs_count": max(runs_count, 1)
        if _source_kind(job) == "adaptation_run"
        else runs_count,
        "agent_version": version_ref(
            agent_versions[job.id],
            source=agent_source or (job.payload or {}).get("source"),
        ),
        "environment_version": version_ref(job.environment_version),
        "agent_policy": environment_policy(job),
        "benchmark_release": benchmark_release_metadata(job),
        "upstream_update": benchmark_upstream_update(
            job, superseded_ids=superseded_ids
        ),
        "last_updated": _isoformat(job.content_updated_at or job.created_at),
        "created_at": _isoformat(job.created_at),
    }


def environment_rows(
    jobs: Sequence[HostedHarnessJob],
) -> list[dict[str, Any]]:
    """The list's rows, batch-hydrating epoch pickability when not pre-annotated."""
    from simulate.models import HarnessAgentVersionRuntime
    from simulate.services.hosted_harness import environment_agent_versions

    last_ids = [
        last_id
        for job in jobs
        if (last_id := getattr(job, "last_execution_id", None)) is not None
    ]
    executions = (
        TestExecution.no_workspace_objects.filter(id__in=last_ids).select_related(
            "agent_version", "run_test"
        )
        if last_ids
        else []
    )
    last_runs = run_summaries(list(executions))
    agents = _agents_by_run_test(jobs)
    build_agents = _agents_by_version(jobs)
    metadata_agents = _agents_by_metadata_definition(jobs, build_agents)
    prefetch_related_objects(
        [job for job in jobs if job.agent_version_id is None and job.run_test_id],
        Prefetch(
            "run_test__agent_version",
            queryset=AgentVersion._base_manager.defer("configuration_snapshot"),
        ),
    )
    agent_versions = environment_agent_versions(jobs)
    agent_version_ids = [
        version.id for version in agent_versions.values() if version is not None
    ]
    runtime_sources = (
        dict(
            HarnessAgentVersionRuntime.no_workspace_objects.filter(
                agent_version_id__in=agent_version_ids
            ).values_list("agent_version_id", "source")
        )
        if agent_version_ids
        else {}
    )
    # Count each relation on its own, after pagination: joining both would
    # visit every pairing of a scenario and a run for each environment.
    ids = [job.id for job in jobs if not hasattr(job, "registered_scenarios")]
    # Removed rows are grouped too, so a job they list has registered a suite even
    # when none of its scenarios is left.
    scenario_counts = (
        dict(
            HostedHarnessScenario.all_objects.filter(job_id__in=ids)
            .order_by()
            .values("job_id")
            .annotate(total=Count("pk", filter=Q(deleted=False)))
            .values_list("job_id", "total")
        )
        if ids
        else {}
    )
    run_count_jobs = [job for job in jobs if not hasattr(job, "simulation_run_count")]
    run_count_ids = [job.id for job in run_count_jobs]
    run_counts = (
        environment_run_counts(
            run_count_ids,
            run_test_by_env={
                job.id: job.run_test_id
                for job in run_count_jobs
                if job.run_test_id is not None
            },
        )
        if run_count_ids
        else {}
    )
    unannotated_pickable = [job for job in jobs if not hasattr(job, "epoch_pickable")]
    if unannotated_pickable:
        from simulate.services.agent_fix_agents import epoch_pickable_ids

        pickable_ids = epoch_pickable_ids(unannotated_pickable)
    else:
        pickable_ids = set()
    active_reviews = _active_source_reviews_by_job(jobs)
    from simulate.services.public_benchmarks import superseded_latest_environment_ids

    superseded_ids = superseded_latest_environment_ids(jobs)
    return [
        {
            **environment_row(
                job,
                registered_scenarios=getattr(
                    job, "registered_scenarios", scenario_counts.get(job.id, 0)
                ),
                scenarios_ever_registered=getattr(
                    job, "scenarios_ever_registered", job.id in scenario_counts
                ),
                runs_count=getattr(
                    job, "simulation_run_count", run_counts.get(job.id, 0)
                ),
                source_review=active_reviews.get(job.id),
                agent_source=(
                    runtime_sources.get(resolved_version.id)
                    if (resolved_version := agent_versions.get(job.id)) is not None
                    else None
                ),
                agent_versions=agent_versions,
                superseded_ids=superseded_ids,
            ),
            "agent": _row_agent(job, agents, build_agents, metadata_agents),
            "last_run": last_runs.get(getattr(job, "last_execution_id", None)),
            "epoch_pickable": getattr(job, "epoch_pickable", job.id in pickable_ids),
        }
        for job in jobs
    ]


def environment_run_counts(
    ids: Sequence[uuid.UUID],
    *,
    run_test_by_env: Mapping[uuid.UUID, uuid.UUID] | None = None,
) -> dict[uuid.UUID, int]:
    """Visible runs per environment on this page (child hosted jobs + SDK executions)."""
    counts = dict(
        HostedHarnessJob.no_workspace_objects.filter(
            user_runs(), execution_not_deleted(), environment_id__in=ids, deleted=False
        )
        .order_by()
        .values("environment_id")
        .annotate(total=Count("pk"))
        .values_list("environment_id", "total")
    )
    if run_test_by_env is None:
        env_run_tests = dict(
            HostedHarnessJob.no_workspace_objects.filter(
                id__in=ids, run_test_id__isnull=False
            ).values_list("id", "run_test_id")
        )
    else:
        env_run_tests = dict(run_test_by_env)
    if env_run_tests:
        sdk_by_run_test = dict(
            user_executions()
            .filter(
                run_test_id__in=set(env_run_tests.values()),
                hosted_harness_job__isnull=True,
            )
            .order_by()
            .values("run_test_id")
            .annotate(total=Count("pk"))
            .values_list("run_test_id", "total")
        )
        for env_id, rt_id in env_run_tests.items():
            extra = sdk_by_run_test.get(rt_id, 0)
            if extra:
                counts[env_id] = counts.get(env_id, 0) + extra
    return counts


_RAW_SIMULATION_SLUG_RE = re.compile(r"^\s*simulation-[0-9a-f]{6,}\s*$", re.IGNORECASE)


def _display_agent_name(
    raw_name: str | None, job: HostedHarnessJob | None = None
) -> str | None:
    if raw_name and not _RAW_SIMULATION_SLUG_RE.match(raw_name.strip()):
        return raw_name
    if job is not None and isinstance(job.payload, dict):
        meta = job.payload.get("metadata")
        if isinstance(meta, dict):
            meta_name = str(meta.get("agent_name") or "").strip()
            if meta_name and not _RAW_SIMULATION_SLUG_RE.match(meta_name):
                return meta_name
    return raw_name or None


def _parse_uuid(value: Any) -> uuid.UUID | None:
    if isinstance(value, uuid.UUID):
        return value
    if not value:
        return None
    try:
        return uuid.UUID(str(value))
    except (TypeError, ValueError):
        return None


def _metadata_agent_version_id(job: HostedHarnessJob) -> uuid.UUID | None:
    metadata = (job.payload or {}).get("metadata") or {}
    for path in AGENT_VERSION_PATHS:
        raw = metadata
        for key in path.split("__"):
            raw = raw.get(key) if isinstance(raw, dict) else None
        parsed = _parse_uuid(raw)
        if parsed is not None:
            return parsed
    return None


def _with_list_agent_name(
    queryset: QuerySet[HostedHarnessJob],
) -> QuerySet[HostedHarnessJob]:
    """Mirror _row_agent before pagination, including legacy, tenant-scoped pins."""
    from simulate.models import AgentDefinition

    def workspace_id(field: Any) -> Coalesce:
        # A workspace-less job may only resolve a workspace-less definition.
        return Coalesce(Cast(field, TextField()), Value(""), output_field=TextField())

    versions = AgentVersion._base_manager.alias(
        scope=workspace_id("agent_definition__workspace_id"),
    ).filter(
        pk=OuterRef("list_version_id"),
        agent_definition__deleted=False,
        agent_definition__organization_id=OuterRef("organization_id"),
        scope=workspace_id(OuterRef("workspace_id")),
    )
    definitions = AgentDefinition.no_workspace_objects.alias(
        scope=workspace_id("workspace_id"),
    ).filter(
        pk=OuterRef("list_definition_id"),
        deleted=False,
        organization_id=OuterRef("organization_id"),
        scope=workspace_id(OuterRef("workspace_id")),
    )
    # Only run-test agents substitute a human label for a generated slug.
    slug = _RAW_SIMULATION_SLUG_RE.pattern
    run_name = Case(
        When(
            (Q(raw_name="") | Q(raw_name__iregex=slug))
            & Q(meta_name__isnull=False)
            & ~Q(meta_name__regex=r"^\s*$")
            & ~Q(meta_name__iregex=slug),
            then=F("meta_name"),
        ),
        default=F("raw_name"),
        output_field=TextField(),
    )
    return queryset.alias(
        raw_name=F("run_test__agent_definition__agent_name"),
        meta_name=KT("payload__metadata__agent_name"),
        list_version_id=Coalesce(
            "agent_version_id", *(metadata_uuid(path) for path in AGENT_VERSION_PATHS)
        ),
        list_definition_id=metadata_uuid("agent_definition_id"),
    ).alias(
        list_agent_name=Case(
            When(
                run_test__isnull=True,
                then=Coalesce(
                    Subquery(versions.values("agent_definition__agent_name")),
                    Subquery(definitions.values("agent_name")),
                ),
            ),
            When(
                Q(run_test__agent_definition__workspace_id=F("workspace_id"))
                | Q(
                    workspace_id__isnull=True,
                    run_test__agent_definition__workspace_id__isnull=True,
                ),
                run_test__agent_definition__organization_id=F("organization_id"),
                run_test__deleted=False,
                run_test__agent_definition__deleted=False,
                then=run_name,
            ),
            output_field=TextField(),
        )
    )


def _metadata_agent_definition_id(job: HostedHarnessJob) -> uuid.UUID | None:
    metadata = (job.payload or {}).get("metadata") or {}
    if not isinstance(metadata, dict):
        return None
    return _parse_uuid(metadata.get("agent_definition_id"))


def _agents_by_run_test(
    jobs: Sequence[HostedHarnessJob],
) -> dict[Any, dict[str, Any]]:
    run_tests = RunTest.no_workspace_objects.filter(
        id__in={job.run_test_id for job in jobs if job.run_test_id},
        deleted=False,
        agent_definition__isnull=False,
        agent_definition__deleted=False,
    ).select_related("agent_definition")
    agents: dict[Any, dict[str, Any]] = {}
    for run_test in run_tests:
        agent = run_test.agent_definition
        if agent is not None:
            agents[run_test.id] = {
                "id": str(agent.id),
                "name": agent.agent_name or None,
            }
    return agents


def _agents_by_version(
    jobs: Sequence[HostedHarnessJob],
) -> dict[Any, dict[str, Any]]:
    direct_ids: set[Any] = set()
    meta_ids: set[uuid.UUID] = set()
    for job in jobs:
        if job.run_test_id is not None:
            continue
        if job.agent_version_id:
            direct_ids.add(job.agent_version_id)
        else:
            meta_version_id = _metadata_agent_version_id(job)
            if meta_version_id is not None:
                meta_ids.add(meta_version_id)
    version_ids = list(direct_ids | meta_ids)
    if not version_ids:
        return {}
    rows = AgentVersion._base_manager.filter(
        id__in=version_ids,
        agent_definition__deleted=False,
    ).values_list(
        "id",
        "agent_definition_id",
        "agent_definition__agent_name",
        "agent_definition__organization_id",
        "agent_definition__workspace_id",
    )
    agents: dict[Any, dict[str, Any]] = {}
    for version_id, definition_id, name, org_id, workspace_id in rows:
        entry = {"id": str(definition_id), "name": name or None}
        if version_id in direct_ids:
            agents[version_id] = entry
        if version_id in meta_ids:
            agents[(org_id, workspace_id, version_id)] = entry
    return agents


def _agents_by_metadata_definition(
    jobs: Sequence[HostedHarnessJob],
    build_agents: Mapping[Any, dict[str, Any]],
) -> dict[tuple[Any, Any, uuid.UUID], dict[str, Any]]:
    from simulate.models import AgentDefinition

    definition_ids: set[uuid.UUID] = set()
    for job in jobs:
        if job.run_test_id is not None:
            continue
        if job.agent_version_id and job.agent_version_id in build_agents:
            continue
        meta_version_id = _metadata_agent_version_id(job)
        if (
            meta_version_id is not None
            and (job.organization_id, job.workspace_id, meta_version_id) in build_agents
        ):
            continue
        definition_id = _metadata_agent_definition_id(job)
        if definition_id is not None and job.organization_id is not None:
            definition_ids.add(definition_id)
    if not definition_ids:
        return {}
    rows = AgentDefinition.no_workspace_objects.filter(
        id__in=definition_ids,
        deleted=False,
    ).values_list("organization_id", "workspace_id", "id", "agent_name")
    return {
        (org_id, workspace_id, definition_id): {
            "id": str(definition_id),
            "name": name or None,
        }
        for org_id, workspace_id, definition_id, name in rows
    }


def _row_agent(
    job: HostedHarnessJob,
    agents: Mapping[Any, dict[str, Any]],
    build_agents: Mapping[Any, dict[str, Any]],
    metadata_agents: Mapping[tuple[Any, Any, uuid.UUID], dict[str, Any]],
) -> dict[str, Any] | None:
    if job.run_test_id:
        agent = agents.get(job.run_test_id)
        if agent is None:
            return None
        # A generated slug can have a different label on each environment.
        return {**agent, "name": _display_agent_name(agent["name"], job)}
    if job.agent_version_id and job.agent_version_id in build_agents:
        return build_agents[job.agent_version_id]
    meta_version_id = _metadata_agent_version_id(job)
    if meta_version_id is not None:
        key = (job.organization_id, job.workspace_id, meta_version_id)
        if key in build_agents:
            return build_agents[key]
    definition_id = _metadata_agent_definition_id(job)
    if definition_id is not None and job.organization_id is not None:
        return metadata_agents.get(
            (job.organization_id, job.workspace_id, definition_id)
        )
    return None


def resolve_environment_agent_id(job: HostedHarnessJob) -> uuid.UUID | None:
    """Return the AgentDefinition UUID owned or tested by ``job``, if any."""
    jobs = [job]
    agents = _agents_by_run_test(jobs)
    build_agents = _agents_by_version(jobs)
    metadata_agents = _agents_by_metadata_definition(jobs, build_agents)
    entry = _row_agent(job, agents, build_agents, metadata_agents)
    if not entry:
        return None
    return _parse_uuid(entry.get("id"))


def version_ref(
    version: AgentVersion | HarnessEnvironmentVersion | None,
    *,
    source: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    if version is None:
        return None
    ref: dict[str, Any] = {
        "id": str(version.id),
        "version_number": version.version_number,
    }
    if isinstance(source, dict):
        git_ref = str(source.get("ref") or "").strip() or None
        commit_sha = str(source.get("commit_sha") or "").strip() or None
        if git_ref:
            ref["ref"] = git_ref
        if commit_sha:
            ref["commit_sha"] = commit_sha
    return ref


def _scenario_history(
    environment_ids: Iterable[uuid.UUID],
) -> dict[Any, list[tuple[str, Any, Any]]]:
    """Each environment's scenario registrations, deleted ones included, in one read."""
    history: dict[Any, list[tuple[str, Any, Any]]] = {}
    # The base manager: the soft-delete and workspace managers would hide the
    # registrations removed after a run, which the run still had.
    rows = HostedHarnessScenario._base_manager.filter(
        job_id__in=list(environment_ids)
    ).values_list("job_id", "scenario_key", "created_at", "deleted", "deleted_at")
    for job_id, key, created_at, deleted, deleted_at in rows:
        if deleted and deleted_at is None:
            # Removed with no time recorded: there's no telling which runs had it.
            continue
        history.setdefault(job_id, []).append((key, created_at, deleted_at))
    return history


def _partial(
    job: HostedHarnessJob | None,
    execution: TestExecution,
    history: dict[Any, list[tuple[str, Any, Any]]],
) -> bool | None:
    """Whether a run picked only some of the scenarios its environment had then.

    Scenarios are counted by key, so trials of one scenario count once, and
    against the registrations that existed when the run was created, so a suite
    extended later doesn't turn an old full run partial.
    """
    if job is None or job.environment_id is None:
        return None
    metadata = (job.payload or {}).get("metadata") or {}
    selected = len(set(metadata.get("selected_scenario_keys") or [])) or int(
        execution.total_scenarios or 0
    )
    started = execution.created_at
    available = {
        key
        for key, created_at, deleted_at in history.get(job.environment_id, [])
        if created_at <= started and (deleted_at is None or deleted_at > started)
    }
    if not selected or not available:
        return None
    return selected < len(available)


def run_summaries(executions: list[TestExecution]) -> dict[Any, dict[str, Any]]:
    if not executions:
        return {}
    ids = [execution.id for execution in executions]
    jobs = {
        job.test_execution_id: job
        for job in HostedHarnessJob.no_workspace_objects.filter(
            test_execution_id__in=ids, deleted=False
        )
        .select_related("environment", "environment_version")
        .defer(
            "stage_outputs",
            "failure",
            "capability_snapshot",
            "environment__stage_outputs",
            "environment__failure",
            "environment__capability_snapshot",
            "environment_version__diff",
            "environment_version__documents",
            "environment_version__snapshot_diff",
        )
    }
    counts = receipt_outcome_counts((), jobs=jobs.values())
    history = _scenario_history(
        {job.environment_id for job in jobs.values() if job.environment_id}
    )
    trials, scenario_rollups, graded, run_numbers = run_verdict_summaries(
        executions, include_run_numbers=True
    )
    summaries = {}
    for execution in executions:
        job = jobs.get(execution.id)
        environment = (job.environment or job) if job else None
        outcomes = (
            counts.get(job.id, {"by_status": {}, "no_score_by_status": {}})
            if job
            else None
        )
        summaries[execution.id] = {
            "kind": RUN_KIND_ENVIRONMENT if job else RUN_KIND_SIMULATE,
            "test_execution_id": str(execution.id),
            "run_test_id": str(execution.run_test_id),
            "run_test_name": execution.run_test.name,
            "run_number": run_numbers.get(execution.id),
            "status": execution.status,
            "environment": (
                {"id": str(environment.id), "name": environment_name(environment)}
                if environment
                else None
            ),
            "agent_version": version_ref(execution.agent_version),
            "environment_version": (
                version_ref(job.environment_version) if job else None
            ),
            "partial": _partial(job, execution, history),
            **outcome_fields(
                status=execution.status,
                receipts=outcomes,
                # A run without receipts has no counts here, so no verdict and no rate.
                calls=None,
            ),
            **trials[execution.id],
            **scenario_rollups[execution.id],
            **graded[execution.id],
            "started_at": _isoformat(execution.started_at),
            "completed_at": _isoformat(execution.completed_at),
        }
    return summaries


def environment_name(job: HostedHarnessJob) -> str:
    """The name a person recognises, in the order the run detail already uses.

    A name set through the rename endpoint wins outright: it is the only one a
    person chose, while everything below it is inferred from the request.
    """
    renamed = str(job.name or "").strip()
    if renamed:
        # Before the payload, which a narrowed read of the job may have left out.
        return renamed[:255]
    payload = job.payload or {}
    metadata = payload.get("metadata") or {}
    source = payload.get("source") or {}
    return _environment_name(
        job.id,
        renamed,
        metadata.get("agent_name"),
        metadata.get("name"),
        source.get("repository"),
    )


def _environment_name(
    job_id: Any, renamed: Any, agent_name: Any, name: Any, repository: Any
) -> str:
    """``environment_name`` from the values it reads."""
    shown = str(renamed or "").strip()
    if shown:
        return shown[:255]
    for value in (agent_name, name):
        value = str(value or "").strip()
        if value:
            return value[:255]
    repo = str(repository or "").strip()
    if repo:
        return repo.rsplit("/", 1)[-1] or repo
    return f"simulation-{str(job_id)[:8]}"


def status_for(
    job: HostedHarnessJob,
    *,
    sources_reading: bool | None = None,
    source_review: HarnessSourceReview | None | _Unset = _UNSET,
) -> str:
    """Collapse the lifecycle into the status-pill states the list draws.

    Everything before the calls start is "building", because from the outside
    acquiring a source and seeding a world are the same activity: the
    environment is not ready yet. An unfinished design says instead whether it is
    still being drafted or waiting on the person (`design_phase`). An open source
    review that is still reading or needs repair/failed blocks "awaiting_approval".
    """
    metadata = (job.payload or {}).get("metadata") or {}
    result = metadata.get("adaptation_result") or {}
    if (metadata.get("adaptation") or {}).get("mode") == "run" and not result.get(
        "run"
    ):
        if (
            job.state in _TERMINAL_FAILED
            or result.get("run_failure")
            or result.get("compose")
        ):
            return STATUS_FAILED
        return STATUS_BUILDING
    if job.state == HostedHarnessJob.State.COMPLETED:
        return STATUS_COMPLETED
    if job.state in _TERMINAL_FAILED:
        return STATUS_FAILED
    if job.state in _RUN_STATES:
        return STATUS_RUNNING
    if job.state == HostedHarnessJob.State.PARKED:
        from simulate.services.harness_build_checkpoint import (
            AWAITING_USER_INPUT_STAGE,
            build_parked,
        )

        if build_parked(job) or job.current_stage == AWAITING_USER_INPUT_STAGE:
            return STATUS_NEEDS_INPUT
        # A copy paused on a question: it waits for the person, as an approval does. A copy
        # carries `metadata.design`, so this comes before the design's own phase.
        return STATUS_AWAITING_APPROVAL
    from simulate.services.harness_designs import AWAITING_REVIEW, design_phase

    active_review: HarnessSourceReview | None | _Unset = (
        source_review
        if not isinstance(source_review, _Unset)
        else _active_source_review(job)
        if sources_reading is None
        else _UNSET
    )
    phase = (
        design_phase(job)
        if isinstance(active_review, _Unset)
        else design_phase(job, source_review=active_review)
    )
    if phase:
        return phase
    adaptation = ((job.payload or {}).get("metadata") or {}).get("adaptation") or {}
    if adaptation.get("mode") == "review":
        asked = getattr(job, "approval_requested", None)
        if asked is None:
            asked = _asked_to_approve().filter(job=job).exists()
        if asked:
            return STATUS_AWAITING_APPROVAL
    from simulate.services.harness_design_review import (
        APPROVED,
        AWAITING_STAGE,
        READING,
        stored_review,
    )

    review_meta = stored_review(job) or {}
    if review_meta.get("status") == READING:
        return STATUS_READING
    if source_status := _source_review_status_for_job(
        job, sources_reading=sources_reading, source_review=active_review
    ):
        return source_status
    if job.current_stage == AWAITING_STAGE:
        return STATUS_AWAITING_APPROVAL
    if (
        job.current_stage == AWAITING_REVIEW
        and review_meta.get("status") != APPROVED
        and not _sources_are_accepting(job, source_review=active_review)
    ):
        return STATUS_AWAITING_APPROVAL
    return STATUS_BUILDING


def agent_type(
    job: HostedHarnessJob, contract: dict[str, Any] | None = None
) -> str | None:
    """Voice, chat, browser, or computer, from the strongest evidence available; ``None``
    for a design whose builder has not decided yet.

    A design (or copy) records its type in ``metadata.design.modality``: set at creation or
    approved by the builder.

    The user's explicit connector wins for voice. Under ``auto`` it is genuinely
    unknown until authoring reports a modality, and chat is the safe default: a
    chat run rendered as chat merely looks plainer, whereas a voice run rendered
    as chat loses its recordings. A chat agent whose contract needs a browser is
    a browser agent. A caller that gives no contract, for an agent whose
    connector names chat, reads chat without a contract read: those callers ask
    only whether it is voice.
    """
    design = ((job.payload or {}).get("metadata") or {}).get("design")
    if isinstance(design, dict):
        decided = design.get("modality")
        return decided if decided in (AGENT_TYPE_VOICE, AGENT_TYPE_CHAT) else None
    agent = (job.payload or {}).get("agent") or {}
    connector = str(agent.get("connector") or "").strip().lower()
    if connector in _VOICE_CONNECTORS:
        return AGENT_TYPE_VOICE
    if _payload_has_desktop(job.payload):
        return AGENT_TYPE_COMPUTER
    if _payload_has_browser(job.payload):
        return AGENT_TYPE_BROWSER
    explicit = bool(connector) and connector != "auto"
    if explicit and contract is None:
        return AGENT_TYPE_CHAT
    if contract is None:
        contract = contract_data(job)
    modality = str((contract or {}).get("modality") or "").strip().lower()
    if modality == AGENT_TYPE_VOICE and not explicit:
        return AGENT_TYPE_VOICE
    if needs_computer(contract):
        return AGENT_TYPE_COMPUTER
    if needs_browser(contract):
        return AGENT_TYPE_BROWSER
    return AGENT_TYPE_CHAT


def scenario_count(
    job: HostedHarnessJob,
    registered: int | None = None,
    *,
    ever_registered: bool | None = None,
) -> int:
    """How many scenarios this environment has, not how many were asked for.

    While authoring is still in progress, incremental indexing writes partial
    registrations (e.g. 1 or 12 of 30); report the target build count until
    authoring finishes so the list, environment header, and builder chat agree.
    Afterwards the registrations are the truth, and they can differ when a
    suite is extended or capped by build yield. Once a suite has been
    registered, an edit that removes every scenario leaves 0; only an
    environment that never registered one reports the target count.
    ``ever_registered`` says whether any registration exists, removed ones
    included, when the caller already knows.
    """
    if (
        job.state
        not in _TERMINAL_FAILED | _RUN_STATES | {HostedHarnessJob.State.COMPLETED}
        and job.current_stage in _AUTHORING_STAGES
        and job.scenario_count
    ):
        return int(job.scenario_count)
    if registered is None:
        registered = getattr(job, "registered_scenarios", None)
    if registered is None:
        registered = job.scenario_registrations.filter(deleted=False).count()
    if registered or not job.scenario_count:
        return int(registered or 0)
    if ever_registered is None:
        ever_registered = getattr(job, "scenarios_ever_registered", None)
    if ever_registered is None:
        # Removed rows included: an edit that removed every scenario leaves them.
        rows = HostedHarnessScenario.all_objects.filter(job_id=job.id)
        ever_registered = rows.exists()
    return 0 if ever_registered else int(job.scenario_count)


def _source_kind(job: HostedHarnessJob) -> str:
    # A design has no source; its row opens the design's own page.
    from simulate.services.harness_designs import is_design

    if (((job.payload or {}).get("metadata") or {}).get("adaptation") or {}).get(
        "mode"
    ) == "run":
        return "adaptation_run"
    if is_design((job.payload or {}).get("metadata") or {}):
        return "design"
    source = (job.payload or {}).get("source") or {}
    return str(source.get("kind") or "") or "unknown"


def _domain(job: HostedHarnessJob) -> str | None:
    """The business area the submitter named, or ``None`` when they named none.

    Nothing infers it: a wrong domain on a list row is worse than a blank one,
    and neither the contract nor the source carries the answer.
    """
    metadata = (job.payload or {}).get("metadata") or {}
    return str(metadata.get("domain") or "").strip()[:255] or None


def _description(contract: dict[str, Any]) -> str | None:
    one_liner = str(contract.get("one_liner") or "").strip()
    return one_liner[:1000] or None


def _tools_count(contract: dict[str, Any]) -> int | None:
    tools = contract.get("tools")
    return len(tools) if isinstance(tools, list) else None


def _sub_goals_count(catalogue: Any) -> int | None:
    """How many sub-goals the catalogue holds, or ``None`` before it exists.

    The catalogue is written a stage after the contract, so a row can have tools
    and still have no sub-goals yet. That gap is reported as absent rather than
    as a zero, which would read as "this environment checks nothing".
    """
    entries = catalogue.get("sub_goals") if isinstance(catalogue, dict) else None
    if not isinstance(entries, list):
        return None
    return sum(1 for entry in entries if isinstance(entry, dict) and entry.get("name"))


def _isoformat(value) -> str | None:
    return value.isoformat() if value else None


_AUTHORING_STAGES: tuple[str, ...] = (
    "acquiring_source",
    "understanding_agent",
    "capturing_site",
    "classifying_site",
    "compiling_replay",
    "generating_environment",
    "building_environment",
    "generating_data",
    "generating_scenarios",
    "validating_environment",
    "validating_scenarios",
)

_CONTRACT_FIELDS = (
    "agent",
    "one_liner",
    "modality",
    "call_direction",
    "domain",
    "system_prompt",
    "system_prompt_origin",
    "system_prompt_excerpt",
    "tools",
    "real_use_cases",
    "real_use_case_details",
    "hard_constraints",
    "hard_constraint_details",
    "runtime",
    "dependencies",
    "runtime_dependencies",
    "implementation",
    "tool_entrypoints",
    # The workers the app's source declares (id, name, tools, allowed tools, binding, address variable, process).
    "workers",
    "data_store",
    "data_schema",
    "data_schema_columns",
    "base_environment",
    "refusal_signature",
    "open_questions",
    "amendments",
    "amendment_details",
    "actors",
    "notes",
    "chosen_evals",
)

_WORLD_RUNTIME_FIELDS = (
    "services",
    "processes",
    "project",
    "managed",
    "overrides",
    "runtime",
    "capabilities",
    "seed",
    "readiness",
)

_SOURCE_FIELDS = (
    "kind",
    "repository",
    "ref",
    "commit_sha",
    "visibility",
    "archive_artifact_id",
    "endpoint",
)

_SETTINGS_FIELDS = ("runtime", "security", "artifacts", "scenario_count", "seed")

_PERSONA_COLUMNS = ("persona", "situation", "outcome")


def _doc_is_hidden(
    doc: Mapping[str, Any],
    hidden: set[str],
    hidden_normalized: set[str],
) -> bool:
    for field in ("scenario_key", "name"):
        raw = doc.get(field)
        if raw:
            text = str(raw)
            if text in hidden:
                return True
            normalized = registration_key(text)
            if normalized and normalized in hidden_normalized:
                return True
    return False


def _visible_actor_scope(
    scenario_docs: object,
    call_actors: object,
    actor_cast: list[ActorRecord],
    hidden_scenarios: Collection[str],
) -> tuple[object, object, list[ActorRecord]]:
    """Filter call_actors, actor_cast, and counted scenario docs for hidden cases."""
    hidden = {str(key) for key in hidden_scenarios if key}
    if not hidden:
        return scenario_docs, call_actors, actor_cast
    from simulate.services.harness_actor_rules import CALLER

    hidden_normalized = {
        normalized for key in hidden if (normalized := registration_key(key))
    }
    docs = (
        [doc for doc in scenario_docs if isinstance(doc, dict)]
        if isinstance(scenario_docs, list)
        else []
    )
    visible_docs: list[dict[str, Any]] = []
    hidden_docs: list[dict[str, Any]] = []
    for doc in docs:
        if _doc_is_hidden(doc, hidden, hidden_normalized):
            hidden_docs.append(doc)
        else:
            visible_docs.append(doc)
    shown_actor_ids = {
        actor_id for doc in visible_docs for actor_id in actor_ids_named(doc)
    }
    if any(not doc.get("starts_with") for doc in visible_docs):
        shown_actor_ids.add(CALLER)
    hidden_only_actor_ids = {
        actor_id for doc in hidden_docs for actor_id in actor_ids_named(doc)
    } - shown_actor_ids
    filtered_call_actors = call_actors
    if isinstance(call_actors, dict) and isinstance(
        call_actors.get("call_actors"), list
    ):
        filtered_call_actors = {
            **call_actors,
            "call_actors": [
                entry
                for entry in call_actors["call_actors"]
                if not (
                    isinstance(entry, dict)
                    and str(entry.get("id") or "") in hidden_only_actor_ids
                )
            ],
        }
    filtered_cast = [
        actor
        for actor in actor_cast
        if str(actor.get("id") or "") not in hidden_only_actor_ids
    ]
    return (
        visible_docs if isinstance(scenario_docs, list) else scenario_docs,
        filtered_call_actors,
        filtered_cast,
    )


def environment_detail(
    job: HostedHarnessJob,
    *,
    contract_version: int = 1,
    audience: str = "customer",
    hidden_scenarios: Collection[str] = (),
) -> dict[str, Any]:
    """The whole environment, section by section, from what the job already holds.

    A section is ``None`` until the stage that produces it has finished, so a
    caller can tell "not built yet" from "built with nothing in it".
    """
    working, from_draft = working_contract(job)
    evidence = _environment_evidence(job)
    if from_draft or job.environment_version_id is not None:
        evidence = replace(evidence, contract=_secret_safe(working))
    contract = evidence.contract
    environment = evidence.environment
    scenario_docs = evidence.scenarios
    catalogue = evidence.sub_goals
    schema_tables = evidence.schema_tables()
    stores = evidence.store_tables(schema_tables)
    registrations = list(
        job.scenario_registrations.filter(deleted=False)
        .select_related("scenario")
        .order_by("created_at")
    )
    receipts = _receipts(job)
    rows = _persona_rows(registrations)
    # Imported here: these modules load hosted_harness, whose import chain reaches back to this module.
    from simulate.services.harness_actor_rules import actor_rules
    from simulate.services.harness_fit import connect_status
    from simulate.services.harness_tool_reach import door_targets

    call_actors = stage_output(job, "call_actors")
    # The environment's files are read only when something on the page names an actor; otherwise the cast is empty
    # and the world's tables are told apart by the first sealing release's rules.
    if _names_actors(call_actors, scenario_docs):
        actor_cast, rules = environment_actor_side(job)
    else:
        actor_cast, rules = [], actor_rules({})
    visible_scenario_docs, visible_call_actors, visible_actor_cast = (
        _visible_actor_scope(scenario_docs, call_actors, actor_cast, hidden_scenarios)
    )
    scenarios = _scenarios(
        registrations,
        scenario_docs,
        catalogue,
        receipts,
        rows,
        targets=door_targets(contract, rules, visible_actor_cast),
        actor_cast=actor_cast,
    )
    personas = _personas(scenarios)
    selected = _selected_evals(job)
    overview = environment_row(job, version_contract(job))
    overview.update(
        {
            # The detail read already has the verified catalogue in hand, so the
            # count is restated from it rather than from the live copy the row
            # fell back to.
            "sub_goals_count": _sub_goals_count(catalogue),
            "description": _description(contract),
            "tools_count": _tools_count(contract),
            "flows_count": _count(contract.get("real_use_cases")),
            "guardrails_count": _count(contract.get("hard_constraints")),
            "personas_count": len(personas) if personas else None,
            "evaluations_count": len(selected),
            "run": _run_link(job),
            "agent": _agent(job),
            "container_image": _container_image_provenance(job),
            "connect": connect_status(job, audience=audience),
        }
    )
    contract_section = _contract_section(
        job,
        evidence,
        schema_tables,
        call_actors=visible_call_actors,
        call_actor_scenarios=visible_scenario_docs,
        rules=rules,
        cast=visible_actor_cast,
    )
    if contract_section is not None:
        # An open draft's contract: shown here, used by no run until it is saved.
        contract_section["from_draft"] = from_draft
    detail = {
        "id": str(job.id),
        "overview": overview,
        "contract": contract_section,
        "world": _world_section_with_surface(
            job, environment, personas, stores, contract=contract, rules=rules
        ),
        "scenarios": scenarios,
        "evaluations": {
            "selected": selected,
            "suggested": _suggested_evals(job),
            "results": _results(receipts),
        },
        "settings": _settings(job),
        "actors_tab": _actors_tab(contract_section),
        "composition": _composition_section(job),
    }
    entrypoints = (contract_section or {}).get("tool_entrypoints")
    if contract_section is not None and entrypoints:
        from simulate.services.harness_tool_source import with_tool_sources

        contract_section["tool_entrypoints"] = with_tool_sources(job, entrypoints)
    if contract_version == 2:
        return environment_detail_v2(
            detail, contract.get("tool_entrypoint_details") or []
        )
    return detail


def _container_image_provenance(job: HostedHarnessJob) -> dict[str, Any] | None:
    """Container-image provenance when this environment (design or composition) came from an image."""
    from simulate.models import HarnessEnvironmentRelease
    from simulate.services.harness_designs import is_design
    from simulate.services.harness_releases import (
        _visible,
        composition_of,
        container_image_provenance,
    )

    metadata = (job.payload or {}).get("metadata") or {}
    if is_design(metadata):
        ref = (metadata.get("design") or {}).get("container_image")
        if isinstance(ref, dict):
            return {
                "image_ref": ref.get("image_ref"),
                "resolved_image_digest": ref.get("resolved_image_digest"),
                "runtime": ref.get("runtime"),
                "inspected_at": ref.get("inspected_at"),
            }

    composition = composition_of(job)
    if composition is not None:
        for entry in reversed(composition.get("environment") or []):
            digest = entry.get("digest") if isinstance(entry, dict) else None
            if not digest:
                continue
            release = _visible(HarnessEnvironmentRelease, job.organization, digest)
            if release is None:
                continue
            provenance = container_image_provenance(release.manifest)
            if provenance is not None:
                return provenance
    return None


def _composition_section(job: HostedHarnessJob) -> dict[str, Any] | None:
    """What a composition is made of (contract §7.6); None for an authored environment."""
    from simulate.models import (
        AgentVersion,
        HarnessEnvironmentRelease,
        HarnessSuiteRelease,
    )
    from simulate.services.harness_releases import (
        _visible,
        composition_of,
        scenario_origin,
    )

    composition = composition_of(job)
    if composition is None:
        return None
    # A copy made for RL "train my whole agent" has no agent of ours bound: the trainer's agent is
    # outside. It still has its releases and tasks to show.
    binding = composition.get("binding") or {}
    suite = _visible(
        HarnessSuiteRelease, job.organization, composition["suite"]["digest"]
    )
    manifest = suite.manifest if suite is not None else {}
    profile = manifest.get("policy_profile") or {}
    environment = _visible(
        HarnessEnvironmentRelease,
        job.organization,
        composition["environment"][-1]["digest"],
    )
    scored = profile.get("scored_agent_rules") or {}
    agent = binding.get("agent") or {}
    version = (
        AgentVersion.no_workspace_objects.filter(id=agent["agent_version_id"])
        .select_related("agent_definition")
        .first()
        if agent.get("agent_version_id")
        else None
    )
    proof = composition.get("binding_proof")
    return {
        "environment": [
            {"digest": entry["digest"], "name": entry["name"]}
            for entry in composition["environment"]
        ],
        "suite": {
            "digest": composition["suite"]["digest"],
            "name": composition["suite"]["name"],
            "parent_digest": (manifest.get("parent") or {}).get("digest"),
            "policy_profile": profile,
            "unscored_agent_rules": [
                {"id": rule["id"], "text": rule.get("text") or ""}
                for rule in ((environment.policy if environment else {}) or {}).get(
                    "rules"
                )
                or []
                if rule.get("class") == "agent_policy" and rule["id"] not in scored
            ],
            "scenarios": [
                {
                    "key": entry["key"],
                    "origin": scenario_origin(entry),
                    "derived_from": entry.get("derived_from"),
                }
                for entry in manifest.get("scenarios") or []
            ],
        },
        "binding": (
            {
                "digest": binding["digest"],
                "mode": binding["mode"],
                "agent_tools": binding.get("agent_tools") or [],
                "tools": binding.get("tools") or [],
            }
            if binding
            else None
        ),
        "agent": {
            **{
                key: agent.get(key)
                for key in ("agent_definition_id", "agent_version_id", "connector")
            },
            "name": (
                version.agent_definition.agent_name or None
                if version is not None
                else None
            ),
            "version_name": (version.version_name or None) if version else None,
        },
        "alignment": composition.get("alignment"),
        "binding_proof": (
            {
                "passed": bool(proof.get("passed")),
                "scenarios": proof.get("scenarios") or {},
            }
            if isinstance(proof, dict)
            else None
        ),
    }


def _environment_evidence(job: HostedHarnessJob) -> EnvironmentEvidence:
    kinds = {
        "contract": dict,
        "environment": dict,
        "scenarios": list,
        "sub_goals": dict,
        "stores": list,
        "source_model": dict,
        "tool_certification": dict,
    }
    documents = {
        output["kind"]: output.get("data")
        for output in job.stage_outputs or []
        if isinstance(output, dict) and output.get("kind") in kinds
    }
    documents.update(
        HostedHarnessStageOutput.no_workspace_objects.filter(
            job=job, kind__in=kinds, deleted=False
        ).values_list("kind", "data")
    )
    values: dict[str, Any] = {
        kind: value if isinstance(value := documents.get(kind), shape) else None
        for kind, shape in kinds.items()
    }
    values["contract"] = _secret_safe(values["contract"] or {})
    return EnvironmentEvidence(**values)


def working_contract(job: HostedHarnessJob) -> tuple[dict[str, Any], bool]:
    """The working copy's contract, and whether it is an open draft's: the draft's, which runs do not use until it
    is saved, else the default version's, as its build sealed it."""
    from simulate.services.harness_versioning.drafts import fresh_draft

    draft = fresh_draft(job, "environment")
    return version_contract(job, draft), draft is not None


def environment_actor_side(
    job: HostedHarnessJob,
) -> tuple[list[ActorRecord], ActorRules]:
    """The cast and sealed actor rules from the files the next edit builds on.

    Best effort: unreadable files give no cast and the first sealing release's rules, logged."""
    from simulate.services.harness_actor_rules import actor_rules, cast_records
    from simulate.services.harness_versioning import drafts
    from simulate.services.hosted_harness import HostedHarnessError

    try:
        files, _ = drafts.edit_side(job, "environment")
        return cast_records(files), actor_rules(files)
    except (S3Error, HTTPError, HostedHarnessError):
        logger.warning(
            "environment_detail_actor_files_unreadable",
            job_id=str(job.id),
            exc_info=True,
        )
        return [], actor_rules({})


def edit_fault_side(
    job: HostedHarnessJob,
) -> tuple[list[FaultTarget] | None, list[ActorRecord]]:
    """The fault targets a scenario-fault edit is judged against, and the cast who could approve a change, from the
    files the next edit builds on.

    Unreadable files fall back to the environment's contract and no cast, logged; the targets are None when the
    contract says nothing of the door."""
    from simulate.services.harness_actor_rules import actor_rules, cast_records
    from simulate.services.harness_tool_reach import door_targets
    from simulate.services.harness_versioning import drafts
    from simulate.services.hosted_harness import HostedHarnessError

    try:
        files, _ = drafts.edit_side(job, "environment")
        cast = cast_records(files)
        return door_targets(working_contract(job)[0], actor_rules(files), cast), cast
    except (S3Error, HTTPError, HostedHarnessError):
        logger.exception(
            "fault_targets_environment_files_unreadable", job_id=str(job.id)
        )
        return door_targets(working_contract(job)[0], actor_rules({}), []), []


def _names_actors(call_actors: object, scenario_docs: object) -> bool:
    """Whether the environment lists actors or any scenario includes one."""
    listed = call_actors.get("call_actors") if isinstance(call_actors, dict) else None
    return bool(listed) or any(
        isinstance(doc, dict) and doc.get("actors")
        for doc in (scenario_docs if isinstance(scenario_docs, list) else [])
    )


def _actors_tab(contract_section: dict[str, Any] | None) -> ActorsTab | None:
    """Whether the Actors tab shows: editable where versioning keeps the cast's drafts, a read-only list where the
    environment has actors without it, else not at all; never while actors are off."""
    from simulate.services.harness_versioning.versions import (
        actors_enabled,
        versioning_enabled,
    )

    if not actors_enabled():
        return None
    if versioning_enabled():
        return "edit"
    if contract_section and contract_section.get("call_actors"):
        return "list"
    return None


def _count(value: Any) -> int | None:
    return len(value) if isinstance(value, list) else None


def _receipts(job: HostedHarnessJob) -> dict[str, HostedHarnessReceipt]:
    """The accepted receipt for each scenario registration, keyed by registration id."""
    return {
        str(receipt.scenario_id): receipt
        for receipt in HostedHarnessReceipt.no_workspace_objects.filter(
            job=job, deleted=False
        ).select_related(
            "scenario",
            "execution",
            "execution__call_execution",
            "scenario__call_execution",
        )
    }


def _receipt_call_metadata(receipt: HostedHarnessReceipt, reg: Any = None) -> Any:
    execution = getattr(receipt, "execution", None)
    if execution is not None:
        call_exec = getattr(execution, "call_execution", None)
        return getattr(call_exec, "call_metadata", None)
    scenario = getattr(receipt, "scenario", None) or reg
    call_exec = (
        getattr(scenario, "call_execution", None) if scenario is not None else None
    )
    return getattr(call_exec, "call_metadata", None)


def _persona_rows(registrations: list) -> dict[str, dict[str, str]]:
    """The persona, situation and outcome cells behind each registration's row."""
    from model_hub.models.develop_dataset import Cell

    row_ids = [reg.dataset_row_id for reg in registrations if reg.dataset_row_id]
    if not row_ids:
        return {}
    cells: dict[str, dict[str, str]] = {}
    for cell in Cell.objects.filter(
        row_id__in=row_ids, column__name__in=_PERSONA_COLUMNS, deleted=False
    ).select_related("column"):
        cells.setdefault(str(cell.row_id), {})[cell.column.name] = cell.value or ""
    return cells


def _persona_of(cells: dict[str, str]) -> dict[str, Any] | None:
    raw = cells.get("persona")
    if not raw:
        return None
    try:
        value = json.loads(raw)
    except ValueError:
        return {"name": raw}
    return value if isinstance(value, dict) else None


def normalize_scenario_persona(raw: Any) -> dict[str, Any] | None:
    """Normalize an authored scenario persona (dict or string) to a dict."""
    if isinstance(raw, dict):
        return raw or None
    if isinstance(raw, str):
        text = raw.strip()
        return {"name": text} if text else None
    return None


def scenario_stage_docs_by_key(job: HostedHarnessJob) -> dict[str, dict[str, Any]]:
    """Index authored scenario docs from a job stage output by normalized scenario_key."""
    docs: Any = None
    for entry in job.stage_outputs or []:
        if isinstance(entry, dict) and entry.get("kind") == "scenarios":
            docs = entry.get("data")
            if isinstance(docs, list) and docs:
                break
    if not (isinstance(docs, list) and docs):
        from simulate.models import HostedHarnessStageOutput

        docs = (
            HostedHarnessStageOutput.no_workspace_objects.filter(
                job=job, kind="scenarios"
            )
            .values_list("data", flat=True)
            .first()
        )
    by_key: dict[str, dict[str, Any]] = {}
    for doc in docs if isinstance(docs, list) else []:
        if isinstance(doc, dict):
            for key in (doc.get("scenario_key"), doc.get("name")):
                normalized = registration_key(key)
                if normalized:
                    by_key.setdefault(normalized, doc)
    return by_key


def _catalogue_index(catalogue: Any) -> dict[str, dict[str, Any]]:
    """Each sub-goal by name: what it checks and whether code or a judge settles it."""
    entries = catalogue.get("sub_goals") if isinstance(catalogue, dict) else None
    index: dict[str, dict[str, Any]] = {}
    for entry in entries or []:
        if not isinstance(entry, dict) or not entry.get("name"):
            continue
        name = str(entry["name"])
        index[name] = {
            "name": name,
            "what": str(entry.get("what") or ""),
            "kind": "judge" if entry.get("judged") else "checkpoint",
            "claim": str(entry.get("judged") or ""),
            "output": str(entry.get("output") or "pass_fail"),
            "overlay": str(entry.get("overlay") or ""),
            "subject": str(entry.get("subject") or "task"),
        }
    return index


def environment_sub_goals(environment: HostedHarnessJob) -> dict[str, dict[str, Any]]:
    """What each sub-goal of an environment checks, by name."""
    return _catalogue_index(stage_output(environment, "sub_goals"))


def sub_goal_catalogue(
    run_test_id, *, test_execution_id=None
) -> dict[str, dict[str, Any]]:
    """What each sub-goal of a run's environment checks, by name, for reading results."""
    jobs = HostedHarnessJob.no_workspace_objects.filter(
        run_test_id=run_test_id, environment_id__isnull=False
    )
    if test_execution_id is not None:
        jobs = jobs.filter(test_execution_id=test_execution_id)
    environment_ids = jobs.order_by("-created_at").values_list(
        "environment_id", flat=True
    )
    for environment in HostedHarnessJob.no_workspace_objects.filter(
        id__in=list(environment_ids)[:1]
    ):
        return environment_sub_goals(environment)
    return {}


def environment_has_tools(run_test_id, *, test_execution_id=None) -> bool:
    """Whether the run's environment declares any tools in its contract."""
    jobs = HostedHarnessJob.no_workspace_objects.filter(
        run_test_id=run_test_id, environment_id__isnull=False
    )
    if test_execution_id is not None:
        jobs = jobs.filter(test_execution_id=test_execution_id)
    environment_ids = list(
        jobs.order_by("-created_at").values_list("environment_id", flat=True)[:1]
    )
    if environment_ids:
        environment = HostedHarnessJob.no_workspace_objects.filter(
            id=environment_ids[0]
        ).first()
    else:
        environment = (
            HostedHarnessJob.no_workspace_objects.filter(
                run_test_id=run_test_id, environment_id__isnull=True
            )
            .order_by("-created_at")
            .first()
        )
    if environment is None:
        return False
    contract = contract_data(environment)
    tools = contract.get("tools")
    if isinstance(tools, list) and len(tools) > 0:
        return True
    workers = contract.get("workers")
    if isinstance(workers, list):
        for worker in workers:
            if isinstance(worker, dict) and worker.get("tools"):
                return True
    return False


def _status_of(reg, receipt: HostedHarnessReceipt | None) -> str:
    from simulate.services.run_results_v3_scoring import HARNESS_PASSED
    from simulate.utils.processing_outcomes import is_harness_verdict_withheld

    if not reg.call_execution_id:
        return "registered"
    if receipt is None:
        return "running"
    if (
        is_harness_verdict_withheld(_receipt_call_metadata(receipt, reg))
        and str(receipt.status or "").strip().lower() in HARNESS_PASSED
    ):
        return "inconclusive"
    return receipt.status


def _scenarios(
    registrations: list,
    docs: Any,
    catalogue: Any,
    receipts: dict[str, HostedHarnessReceipt],
    rows: dict[str, dict[str, str]],
    *,
    targets: list[FaultTarget] | None,
    actor_cast: list[ActorRecord],
) -> list[dict[str, Any]]:
    from simulate.services.harness_actor_labels import resolved_scenario_actors
    from simulate.services.harness_tool_reach import door_problem

    # A registration pairs with the document holding its exact key first (a document's
    # own key before another's name), then by the slug, which two keys can share.
    listed = [
        doc for doc in (docs if isinstance(docs, list) else []) if isinstance(doc, dict)
    ]
    exact: dict[str, dict[str, Any]] = {}
    by_key: dict[str, dict[str, Any]] = {}
    for field in ("scenario_key", "name"):
        for doc in listed:
            if doc.get(field):
                exact.setdefault(str(doc[field]), doc)
    for doc in listed:
        for key in (doc.get("scenario_key"), doc.get("name")):
            normalized = registration_key(key)
            if normalized:
                by_key.setdefault(normalized, doc)
    goals = _catalogue_index(catalogue)
    scenarios: list[dict[str, Any]] = []
    for reg in registrations:
        platform_name = getattr(reg.scenario, "name", "") or ""
        doc = (
            exact.get(str(reg.scenario_key or ""))
            or by_key.get(registration_key(reg.scenario_key))
            or {}
        )
        cells = rows.get(str(reg.dataset_row_id), {}) if reg.dataset_row_id else {}
        fixture = doc.get("fixture")
        steps = doc.get("steps")
        actors = call_actor_entries(doc.get("actors")) or []
        scenarios.append(
            {
                "scenario_key": reg.scenario_key,
                "scenario_id": str(reg.scenario_id),
                "name": platform_name or doc.get("name") or reg.scenario_key,
                "instruction": getattr(reg.scenario, "prompt", None)
                or doc.get("instruction")
                or "",
                "use_case": doc.get("use_case")
                or getattr(reg.scenario, "use_case", None)
                or None,
                "branch": doc.get("branch") or None,
                "tests": doc.get("tests") or None,
                "fixture": fixture if isinstance(fixture, dict) else None,
                "steps": steps if isinstance(steps, int) else None,
                "sub_goals": [
                    goals.get(name, {"name": name})
                    for name in doc.get("sub_goals") or []
                    if isinstance(name, str)
                ],
                # Each as the scenario holds it, with who it is and when it comes in, resolved against the cast.
                "actors": [
                    {**entry, **resolved}
                    for entry, resolved in zip(
                        actors,
                        resolved_scenario_actors(actors, actor_cast),
                        strict=True,
                    )
                ],
                "door_problem": door_problem(
                    faults=doc.get("faults"), actors=actors, targets=targets
                ),
                "persona": _persona_of(cells)
                or normalize_scenario_persona(doc.get("persona")),
                "situation": cells.get("situation") or None,
                "outcome": cells.get("outcome") or None,
                "status": _status_of(reg, receipts.get(str(reg.id))),
                "call_execution_id": (
                    str(reg.call_execution_id) if reg.call_execution_id else None
                ),
                **(
                    {"surface_task": doc["surface_task"]}
                    if isinstance(doc.get("surface_task"), dict)
                    and doc.get("surface_task")
                    else {}
                ),
            }
        )
    return scenarios


def _personas(scenarios: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Distinct callers across the suite, each with the scenarios it appears in."""
    seen: dict[str, dict[str, Any]] = {}
    for scenario in scenarios:
        persona = scenario.get("persona")
        if not persona:
            continue
        key = str(persona.get("name") or scenario["scenario_key"])
        entry = seen.setdefault(key, {**persona, "scenario_keys": []})
        entry["scenario_keys"].append(scenario["scenario_key"])
    return list(seen.values())


def eval_modality(job: HostedHarnessJob) -> str:
    """The modality the eval catalogue is filtered by: ``voice`` or ``text``.

    Which sources an eval can read is decided by what a run leaves behind, a
    recording or a transcript, so this follows the agent type rather than the
    connector, which for ``auto`` can still turn out to be either.
    """
    return "voice" if agent_type(job) == AGENT_TYPE_VOICE else "text"


def _selected_evals(job: HostedHarnessJob) -> list[dict[str, Any]]:
    """The platform evals bound to this environment's run test, in the order chosen.

    Only the rows that carry a mapping. A row with an empty mapping is one
    ingestion made for one of the harness's own result columns: it is bound to
    the run, but nobody selected it, it is not a "selected eval", and it does
    not count toward the cap of 8.

    Each row is the same entry the picker shows, built from the mapping that is
    actually stored — so what was shown when it was added is what runs — plus
    its `id`, which is what remove addresses, and `runnable`. `runnable` is
    false for an eval whose stored mapping reads the call recording when the
    job's artifact level keeps none, since it has nothing to grade there; the
    row is still listed, never dropped, so it can be seen and removed.
    """
    from simulate.services.eval_config_edit import is_harness_managed
    from simulate.services.harness_eval_suggestions import eval_requirement
    from simulate.services.harness_evals import (
        _required_keys,
        eval_entry,
        reads_recording,
        recordings_kept,
        selected_eval_configs,
    )

    run_test = job.run_test if job.run_test_id else None
    if run_test is None:
        return []
    modality = eval_modality(job)
    keeps_recordings = recordings_kept(job.artifact_level)
    rows: list[dict[str, Any]] = []
    configs = selected_eval_configs(run_test, mapping_only=True)
    labels = _scenario_column_labels(run_test, configs)
    for config in configs:
        # `eval_template` is a non-nullable FK joined by `select_related`, so
        # this is never `None` regardless of the template's own soft-delete
        # state.
        template = config.eval_template
        # `inputs` must be built from the mapping narrowed to the template's
        # live `required_keys`, not the raw stored mapping — otherwise, if the
        # template later drops a required key, `inputs` ends up with more
        # rows than `required_keys` has names.
        required_keys = set(_required_keys(template))
        entry = eval_entry(
            template,
            {
                key: value if isinstance(value, str) else json.dumps(value)
                for key, value in (config.mapping or {}).items()
                if key in required_keys
            },
            modality,
            labels,
        )
        # The name a person added is the config's own, which is what add and
        # remove address; for a row this endpoint created the two are equal.
        entry["name"] = str(config.name or entry["name"])
        # Realigned to the stored mapping's own keys rather than the
        # template's current `required_keys`: the mapping is a snapshot taken
        # when the eval was added, so `inputs` (built from it) and a live
        # `required_keys` could otherwise diverge if the template changes
        # afterwards. Intersected against the template's own stored order,
        # not `sorted(mapping)`, since `required_keys` and `inputs` carry
        # different orders on purpose.
        entry["required_keys"] = [
            key for key in _required_keys(template) if key in (config.mapping or {})
        ]
        # `editable` follows the one rule the run test's eval list applies:
        # only a harness-managed row is locked, and none reaches this list.
        rows.append(
            {
                **entry,
                "id": str(config.id),
                "runnable": keeps_recordings or not reads_recording(config.mapping),
                "editable": not is_harness_managed(config),
                **eval_requirement(config),
            }
        )
    return rows


def _suggested_evals(job: HostedHarnessJob) -> list[dict[str, Any]]:
    from simulate.services.harness_eval_suggestions import suggested_evals

    return suggested_evals(
        job, job.run_test if job.run_test_id else None, eval_modality(job)
    )


def _scenario_column_labels(run_test, configs) -> dict[str, str]:
    """Column names for the mapping values that are ids of this run's scenario columns.

    The picker stores a scenario column by its id; the name is what a person
    recognises. Only columns of this run's own scenario datasets are named, so
    an id pointing anywhere else is shown as it was stored.
    """
    from model_hub.models.develop_dataset import Column

    raw_by_id: dict[str, set[str]] = {}
    for config in configs:
        for value in (config.mapping or {}).values():
            try:
                raw_by_id.setdefault(str(uuid.UUID(str(value))), set()).add(value)
            except ValueError:
                continue
    if not raw_by_id:
        return {}
    dataset_ids = run_test.scenarios.values_list("dataset_id", flat=True)
    return {
        raw: str(name)
        for column_id, name in Column.objects.filter(
            id__in=raw_by_id, dataset_id__in=dataset_ids
        ).values_list("id", "name")
        for raw in raw_by_id[str(column_id)]
    }


def _results(receipts: dict[str, HostedHarnessReceipt]) -> list[dict[str, Any]]:
    """Per-scenario verdicts from the accepted receipts, in the platform eval shape."""
    from simulate.services.hosted_harness_ingestion import (
        _receipt_evaluation_coverage,
        _receipt_evaluations,
        withheld_receipt,
    )
    from simulate.services.run_results_v3_scoring import HARNESS_PASSED
    from simulate.utils.processing_outcomes import is_harness_verdict_withheld

    results = []
    for receipt in receipts.values():
        body = receipt.body if isinstance(receipt.body, dict) else {}
        withheld = is_harness_verdict_withheld(_receipt_call_metadata(receipt))
        graded = (
            withheld_receipt({**body, "status": receipt.status}) if withheld else body
        )
        status = (
            "inconclusive"
            if withheld and str(receipt.status or "").strip().lower() in HARNESS_PASSED
            else receipt.status
        )
        results.append(
            {
                "scenario_key": receipt.scenario.scenario_key,
                "status": status,
                "attempt_number": receipt.attempt_number,
                "evaluations": _receipt_evaluations(graded),
                "coverage": _receipt_evaluation_coverage(graded),
            }
        )
    return sorted(results, key=lambda item: item["scenario_key"])


def _contract_section(
    job: HostedHarnessJob,
    evidence: EnvironmentEvidence,
    schema_tables: list[dict[str, Any]] | None,
    *,
    call_actors: object,
    call_actor_scenarios: object = None,
    rules: ActorRules,
    cast: list[ActorRecord],
) -> dict[str, Any] | None:
    contract = evidence.contract
    if not contract:
        return None
    section: dict[str, Any] = {field: contract.get(field) for field in _CONTRACT_FIELDS}
    if not has_verified_system_prompt(contract):
        section["system_prompt"] = None
        section["system_prompt_origin"] = None
    if schema_tables is not None:
        section["data_schema_tables"] = schema_tables
        section["data_schema_columns"] = {
            table["name"]: table["columns"] for table in schema_tables
        }
    if evidence.tool_certification is not None:
        section["tool_certification"] = evidence.tool_certification.get("tools", [])
    declared = contract.get("workers")
    section["workers"] = [
        _contract_worker(one)
        for one in (declared if isinstance(declared, list) else [])
        if isinstance(one, dict) and one.get("id")
    ]
    section["amendments"] = _amendments(contract.get("amendments"))
    section["sub_goals"] = _catalogue_entries(evidence.sub_goals)
    goal_names = {goal["name"] for goal in section["sub_goals"]}
    for field in ("hard_constraint_details", "real_use_case_details"):
        if isinstance(section[field], list):
            section[field] = [
                {
                    key: value
                    for key, value in item.items()
                    if key != "sub_goal" or value in goal_names
                }
                for item in section[field]
            ]
    section["call_actors"] = _call_actor_list(
        call_actors,
        evidence.scenarios if call_actor_scenarios is None else call_actor_scenarios,
    )
    section["end_conditions"] = _end_conditions(job, contract, evidence.scenarios)
    section["provenance"] = _provenance(job, evidence.environment)
    from simulate.services.harness_tool_reach import (
        door_reach,
        fault_targets,
        production_only,
        tool_status,
    )

    # Which tools the world's door stands in front of: actors act and faults apply only on those.
    section["door_reach"] = door_reach(contract)
    section["production_only"] = production_only(contract)
    section["tool_status"] = tool_status(contract)
    section["fault_targets"] = fault_targets(contract, rules, cast)
    section["untestable_rules"] = _contract_untestable_rules(job, contract)
    return section


def _has_environment_stage_output(job: HostedHarnessJob) -> bool:
    if getattr(job, "pk", None) is not None:
        return stage_output(job, "environment") is not None
    return any(
        isinstance(output, dict)
        and output.get("kind") == "environment"
        and output.get("data") is not None
        for output in getattr(job, "stage_outputs", None) or []
    )


def _contract_untestable_rules(
    job: HostedHarnessJob, contract: Mapping[str, Any]
) -> list[dict[str, Any]]:
    from simulate.services.harness_design_contract import (
        detect_untestable_rules,
        merge_untestable_rules,
        numbered_items,
        unsupported_tools,
    )
    from simulate.services.harness_design_review import extract_runtime_untestable_rules

    contract_rules = [
        {"id": item_id, "text": text}
        for item_id, text in numbered_items(contract.get("hard_constraints"), "rule")
        if text.strip()
    ]
    runtime = extract_runtime_untestable_rules(job, contract_rules)
    rules_by_id = {rule["id"]: rule for rule in contract_rules}
    rules_by_text = {rule["text"].strip().casefold(): rule for rule in contract_rules}
    if _has_environment_stage_output(job):
        return merge_untestable_rules(
            runtime,
            rules_by_id=rules_by_id,
            rules_by_text=rules_by_text,
        )
    pre = detect_untestable_rules(contract_rules, unsupported_tools(contract))
    return merge_untestable_rules(
        [*pre, *runtime],
        rules_by_id=rules_by_id,
        rules_by_text=rules_by_text,
    )


def _catalogue_entries(catalogue: Any) -> list[dict[str, Any]]:
    """The sub-goal catalogue with the code that settles each entry.

    The same entries the scenarios reference by name, carried whole here so the
    contract can show what a checkpoint actually asserts. ``check`` is the
    Python ALK wrote; a judged sub-goal has none and carries its claim instead.
    """
    entries = catalogue.get("sub_goals") if isinstance(catalogue, dict) else None
    goals: list[dict[str, Any]] = []
    for entry in entries or []:
        if not isinstance(entry, dict) or not entry.get("name"):
            continue
        judged = str(entry.get("judged") or "")
        goals.append(
            {
                "name": str(entry["name"]),
                "what": str(entry.get("what") or ""),
                "kind": "judge" if judged else "checkpoint",
                "claim": judged,
                "check": str(entry.get("check") or ""),
                "output": str(entry.get("output") or "pass_fail"),
                "overlay": str(entry.get("overlay") or ""),
            }
        )
    return goals


def call_actor_labels(job: HostedHarnessJob) -> dict[str, str]:
    """How the scenario filter names each of the environment's actors: every actor in its `actors.json`, world-only
    ones included, over the speaking actors the actor list stage output kept for environments without one."""
    from django.core.cache import cache

    from simulate.services.harness_versioning import drafts, hashing
    from simulate.services.hosted_harness import HostedHarnessError

    labels = call_actor_choice_labels(stage_output(job, "call_actors"))
    try:
        files, key = drafts.edit_side(job, "environment")
    except (S3Error, HTTPError, HostedHarnessError):
        # The labels are a convenience: storage that cannot be read keeps the list's own names.
        logger.exception("scenario_filter_actor_names_unreadable", job_id=str(job.id))
        return labels
    cache_key = f"simulate:actor-names:{key}" if key else None
    names = cache.get(cache_key) if cache_key else None
    if names is None:
        names = hashing.actor_names(files) or {}
        if cache_key:
            cache.set(cache_key, names, 3600)
    labels.update(
        {
            actor_id: name
            for actor_id, name in names.items()
            if actor_id not in (hashing.ACTOR_LIMITS_KEY, hashing.ACTOR_OTHER_KEY)
        }
    )
    return labels


def _call_actor_list(listing: object, scenario_docs: object) -> list[ContractCallActor]:
    """The environment's actors, each with how many scenarios include it."""
    included: dict[str, int] = {}
    for doc in scenario_docs if isinstance(scenario_docs, list) else []:
        for one in doc.get("actors") or [] if isinstance(doc, dict) else []:
            if isinstance(one, dict) and one.get("id"):
                included[str(one["id"])] = included.get(str(one["id"]), 0) + 1
    entries = listing.get("call_actors") if isinstance(listing, dict) else None
    return [
        cast(
            ContractCallActor,
            {**entry, "scenarios_count": included.get(str(entry["id"]), 0)},
        )
        for entry in entries or []
        if isinstance(entry, dict) and entry.get("id")
    ]


def _end_conditions(
    job: HostedHarnessJob, contract: dict[str, Any], scenario_docs: Any
) -> dict[str, Any]:
    """What stops a run, from the values that actually stop it.

    Only two limits truncate a run: a chat scenario's own turn budget and the job's
    wall-clock ceiling; a call has no turn budget. Everything else is a way the conversation ended, which
    the platform records per call rather than deciding up front, so the reasons
    travel as the vocabulary a caller may see rather than as thresholds.
    """
    runtime = (job.payload or {}).get("runtime") or {}
    voice = agent_type(job, contract) == AGENT_TYPE_VOICE
    conditions = {
        "max_turns": None if voice else _max_turns(scenario_docs),
        "max_duration_seconds": runtime.get("max_duration_seconds"),
        "clock": "real-time" if voice else "stepped",
        "ended_reasons": canonical_ended_reasons(),
        **ended_reason_groups(voice=voice),
    }
    seed = (job.payload or {}).get("seed")
    if type(seed) is int:
        conditions["seed"] = {"value": str(seed), "controls": ["scenario_world_rng"]}
    return conditions


def _max_turns(docs: Any) -> int | None:
    """The largest turn budget any scenario carries, or ``None`` before authoring.

    Scenarios may each set their own, so a single number can only honestly be
    the ceiling across the suite. The documents are passed in because the detail
    read has already loaded them; fetching them again would cost a second query
    for a number already in hand.
    """
    budgets = [
        doc["max_turns"]
        for doc in (docs if isinstance(docs, list) else [])
        if isinstance(doc, dict) and isinstance(doc.get("max_turns"), int)
    ]
    return max(budgets) if budgets else None


def _contract_worker(worker: dict[str, Any]) -> ContractWorker:
    """A declared worker, its allowed tools kept only when narrower than the tools its code holds."""
    tools = [str(one) for one in worker.get("tools") or [] if isinstance(one, str)]
    allowed = worker.get("allowed_tools")
    allowed = [str(one) for one in allowed] if isinstance(allowed, list) else []
    narrower = bool(allowed) and any(tool not in allowed for tool in tools)
    binding = worker.get("binding")
    raw_name = worker.get("name")
    name = raw_name if isinstance(raw_name, str) else ""
    out: ContractWorker = {
        "id": str(worker["id"]),
        "display_name": name.strip() or str(worker["id"]),
        "tools": tools,
        "allowed_tools": allowed if narrower else [],
        "tools_shown": allowed if narrower else tools,
        "binding": binding if binding in ("separate", "shared") else "not_declared",
        # No trial here: a separate worker's hold is not known until one shows it.
        "enforcement": (enforcement := worker_enforcement(binding)),
        "enforcement_label": WORKER_ENFORCEMENT_LABELS[enforcement],
    }
    if isinstance(worker.get("name"), str):
        out["name"] = worker["name"]
    if isinstance(worker.get("address_env"), str):
        out["address_env"] = worker["address_env"]
    if isinstance(worker.get("process"), str):
        out["process"] = worker["process"]
    return out


def version_participants(version: AgentVersion) -> list[ContractWorker]:
    """The workers the newest environment built for this agent version declares, as its Workers card shows them;
    empty when no environment was built for it or its app declares none."""
    built = (
        HarnessEnvironmentVersion.no_workspace_objects.filter(
            agent_version=version,
            organization_id=version.organization_id,
            status=VersionStatus.ACTIVE,
        )
        .order_by("-created_at")
        .only("documents")
        .first()
    )
    contract = (built.documents or {}).get("contract") if built is not None else None
    declared = contract.get("workers") if isinstance(contract, dict) else None
    return [
        _contract_worker(one)
        for one in (declared if isinstance(declared, list) else [])
        if isinstance(one, dict) and one.get("id")
    ]


def _amendments(value: Any) -> list[dict[str, str]]:
    """ALK's amendment lines split into the subject changed and the reason why.

    ALK writes one sentence per amendment in a ``subject: reason`` shape
    (``tool removed - lookup_order: no runnable seam``). Splitting here rather
    than in the client keeps the reading of ALK's format in one place, and a
    line that does not carry a reason is kept whole instead of being dropped.
    """
    amendments: list[dict[str, str]] = []
    for entry in value or []:
        if not isinstance(entry, str) or not entry.strip():
            continue
        subject, separator, note = entry.partition(": ")
        if separator and subject.strip() and note.strip():
            amendments.append({"subject": subject.strip(), "note": note.strip()})
        else:
            amendments.append({"subject": "", "note": entry.strip()})
    return amendments


def _provenance(job: HostedHarnessJob, environment: Any) -> dict[str, Any]:
    """Where the contract was read from and what read it, from stored columns only."""
    source = (job.payload or {}).get("source") or {}
    attempt = job.attempts.order_by("-attempt_number").first()
    started, completed = _authoring_window(attempt)
    managed = environment.get("managed") if isinstance(environment, dict) else None
    return {
        "source": {
            field: source.get(field)
            for field in _SOURCE_FIELDS
            if source.get(field) is not None
        },
        "built_by": None if managed is None else ("alk" if managed else "repository"),
        "attempt": attempt.attempt_number if attempt else None,
        "snapshot": attempt.snapshot_name if attempt else None,
        "digests": {
            "source": attempt.source_digest if attempt else None,
            "bundle": (attempt.bundle_digest if attempt else None) or job.bundle_digest,
            "snapshot": attempt.snapshot_digest if attempt else None,
        },
        "authored_at": {"started": started, "completed": completed},
    }


def _authoring_window(attempt) -> tuple[str | None, str | None]:
    """When authoring started and when the first post-authoring stage began."""
    if attempt is None:
        return None, None
    started = completed = None
    for event in attempt.events.filter(accepted=True).order_by("sequence"):
        if started is None and event.stage in _AUTHORING_STAGES:
            started = event.emitted_at
        if event.event_type != "stage_changed" or started is None:
            continue
        target = (event.payload or {}).get("to")
        if target and target not in _AUTHORING_STAGES and completed is None:
            completed = event.emitted_at
    return _isoformat(started), _isoformat(completed)


def _world_section(
    environment: Any,
    personas: list[dict[str, Any]],
    stores: Any,
    *,
    contract: dict[str, Any],
    rules: ActorRules,
) -> dict[str, Any] | None:
    if not isinstance(environment, dict) and not personas and not stores:
        return None
    tables = _world_tables(stores, contract, rules)
    runtime = (
        {
            field: environment.get(field)
            for field in _WORLD_RUNTIME_FIELDS
            if field in environment
        }
        if isinstance(environment, dict)
        else {}
    )
    return {
        "runtime": runtime,
        "personas": personas,
        "stores": stores if isinstance(stores, list) else [],
        "tables": tables,
        "total_rows": sum(table["rows"] for table in tables),
    }


_TABLE_SCHEMA_CONTAINER_KEYS = frozenset(
    {
        "type",
        "description",
        "title",
        "required",
        "additionalProperties",
        "$schema",
        "items",
    }
)


def _field_type(kind: Any) -> str:
    """Normalize a column type descriptor to text without raw container repr strings."""
    if isinstance(kind, str):
        return kind.strip()
    if isinstance(kind, dict):
        for key in ("type", "native_type", "data_type", "sql_type", "column_type"):
            value = kind.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
            if isinstance(value, list):
                parts = [
                    item.strip()
                    for item in value
                    if isinstance(item, str) and item.strip()
                ]
                if parts:
                    return " | ".join(parts)
        return ""
    return ""


def _fields_from_mapping(
    mapping: Mapping[Any, Any], *, wrapped: bool
) -> list[TableField]:
    result: list[TableField] = []
    for field_name, kind in mapping.items():
        name = str(field_name or "").strip()
        if not name:
            continue
        if isinstance(kind, str):
            result.append({"name": name, "type": kind.strip()})
        elif isinstance(kind, dict):
            field_type = _field_type(kind)
            if wrapped or field_type or not kind:
                result.append({"name": name, "type": field_type})
    return result


def _fields_from_list(entries: list[Any]) -> list[TableField]:
    result: list[TableField] = []
    for entry in entries:
        if isinstance(entry, str):
            name = entry.strip()
            if name:
                result.append({"name": name, "type": ""})
        elif isinstance(entry, dict):
            raw_name = entry.get("name") or entry.get("column") or entry.get("field")
            name = str(raw_name).strip() if isinstance(raw_name, str) else ""
            if name:
                result.append({"name": name, "type": _field_type(entry)})
    return result


def _table_fields(spec: Any) -> list[TableField]:
    """Extract normalized `{name, type}` columns from a contract `data_schema` table entry."""
    if isinstance(spec, list):
        return _fields_from_list(spec)
    if not isinstance(spec, dict):
        return []
    for key in ("fields", "columns"):
        nested = spec.get(key)
        if isinstance(nested, dict):
            return _fields_from_mapping(nested, wrapped=True)
        if isinstance(nested, list):
            return _fields_from_list(nested)
    properties = spec.get("properties")
    if isinstance(properties, dict):
        return _fields_from_mapping(properties, wrapped=True)
    items = spec.get("items")
    if isinstance(items, dict) and isinstance(items.get("properties"), dict):
        return _fields_from_mapping(items["properties"], wrapped=True)
    if (
        spec.get("type") in ("object", "array")
        and set(spec) <= _TABLE_SCHEMA_CONTAINER_KEYS
    ):
        return []
    return _fields_from_mapping(spec, wrapped=False)


def _lookup_table_in_mapping(mapping: Mapping[Any, Any], name: str) -> Any:
    if name in mapping:
        return mapping[name]
    if "." not in name:
        matches = [
            value
            for identity, value in mapping.items()
            if isinstance(identity, str) and identity.rsplit(".", 1)[-1] == name
        ]
        if len(matches) == 1:
            return matches[0]
    return None


def _is_table_map_wrapper(value: Any) -> bool:
    return (
        isinstance(value, dict)
        and bool(value)
        and all(isinstance(entry, dict) for entry in value.values())
        and not (set(value) & {"fields", "columns", "properties"})
    )


def _schema_entry_for_table(schema: dict[str, Any], name: str) -> Any:
    direct = _lookup_table_in_mapping(schema, name)
    if direct is not None and (name != "tables" or not _is_table_map_wrapper(direct)):
        return direct
    nested_tables = schema.get("tables")
    if isinstance(nested_tables, dict):
        found = _lookup_table_in_mapping(nested_tables, name)
        if found is not None:
            return found
    elif isinstance(nested_tables, list):
        for entry in nested_tables:
            if not isinstance(entry, dict):
                continue
            entry_name = entry.get("name") or entry.get("table")
            if not isinstance(entry_name, str):
                continue
            if entry_name == name or (
                "." not in name and entry_name.rsplit(".", 1)[-1] == name
            ):
                return entry
    return None


def _world_tables(
    stores: Any, contract: dict[str, Any], rules: ActorRules
) -> list[WorldTable]:
    """The world's own tables across its stores, with their seeded rows, the store they live in and the fields the
    contract's data schema gives them. The harness's own tables, by the sealed rules, are never the world's."""
    from simulate.services.harness_actor_rules import harness_table

    schema = contract.get("data_schema")
    schema = schema if isinstance(schema, dict) else {}
    tables: list[WorldTable] = []
    for store in stores if isinstance(stores, list) else []:
        if not isinstance(store, dict):
            continue
        note = " · ".join(
            str(part) for part in (store.get("capability"), store.get("engine")) if part
        )
        for table in store.get("tables") or []:
            name = str(table.get("name") or "") if isinstance(table, dict) else ""
            if not name or harness_table(name, rules):
                continue
            fields = _table_fields(_schema_entry_for_table(schema, name))
            if not fields and isinstance(table.get("columns"), list):
                fields = _fields_from_list(table["columns"])
            rows = table.get("rows")
            row_count = (
                rows if isinstance(rows, int) and not isinstance(rows, bool) else 0
            )
            tables.append(
                {
                    "name": name,
                    "rows": row_count,
                    "note": note or None,
                    "fields": fields,
                }
            )
    return tables


def _agent(job: HostedHarnessJob) -> dict[str, Any] | None:
    """The agent under test, as the platform recorded it for this environment's run."""
    from simulate.models import AgentDefinition, AgentVersion, RunTest
    from simulate.services.harness_versioning.versions import default_agent_version_id
    from simulate.services.hosted_harness import unpinned_agent_version

    run_test = (
        RunTest.no_workspace_objects.filter(id=job.run_test_id, deleted=False)
        .select_related("agent_definition")
        .first()
        if job.run_test_id
        else None
    )
    definition = getattr(run_test, "agent_definition", None)
    if definition is not None and definition.deleted:
        definition = None
    metadata_version = None
    if definition is None and job.agent_version is not None:
        candidate = job.agent_version.agent_definition
        if candidate is not None and not candidate.deleted:
            definition = candidate
    if definition is None and job.run_test_id is None:
        workspace_id = job.workspace_id
        meta_version_id = _metadata_agent_version_id(job)
        if meta_version_id is not None:
            version_workspace_filter = (
                Q(agent_definition__workspace_id=workspace_id)
                if workspace_id is not None
                else Q(agent_definition__workspace__isnull=True)
            )
            metadata_version = (
                AgentVersion._base_manager.select_related("agent_definition")
                .filter(
                    version_workspace_filter,
                    id=meta_version_id,
                    agent_definition__organization_id=job.organization_id,
                    agent_definition__deleted=False,
                )
                .first()
            )
            if metadata_version is not None:
                definition = metadata_version.agent_definition
        if definition is None:
            meta_definition_id = _metadata_agent_definition_id(job)
            if meta_definition_id is not None:
                definition_workspace_filter = (
                    Q(workspace_id=workspace_id)
                    if workspace_id is not None
                    else Q(workspace__isnull=True)
                )
                definition = AgentDefinition.no_workspace_objects.filter(
                    definition_workspace_filter,
                    id=meta_definition_id,
                    organization_id=job.organization_id,
                    deleted=False,
                ).first()
    if definition is None:
        return None
    pinned = default_agent_version_id(job)
    version = (
        (AgentVersion._base_manager.filter(id=pinned).first() if pinned else None)
        or metadata_version
        or (unpinned_agent_version(job) if run_test is not None else None)
    )
    if version is not None and version.agent_definition_id != definition.id:
        version = definition.active_version
    return {
        "id": str(definition.id),
        "name": _display_agent_name(definition.agent_name or None, job),
        "provider": definition.provider or None,
        "versions_count": definition.version_count,
        "active_version": f"v{version.version_number}" if version else None,
    }


def _run_link(job: HostedHarnessJob) -> dict[str, Any]:
    latest_run = user_environment_runs(job).order_by("-created_at", "-id").first()
    run_test_id = str(job.run_test_id) if job.run_test_id else None
    test_execution_id = (
        str(latest_run.test_execution_id)
        if latest_run and latest_run.test_execution_id
        else None
    )
    return {
        "run_test_id": run_test_id,
        "test_execution_id": test_execution_id,
        "simulation_url": (
            f"/dashboard/simulate/environments/{job.id}/runs/{run_test_id}/{test_execution_id}"
            if run_test_id and test_execution_id
            else None
        ),
    }


def _settings(job: HostedHarnessJob) -> dict[str, Any]:
    """The build request with every secret value removed, plus the one key a person can set."""
    from simulate.services.harness_credentials import is_credential_file_ref

    payload = job.payload or {}
    agent = payload.get("agent") or {}
    source = payload.get("source") or {}
    settings = {field: payload.get(field) for field in _SETTINGS_FIELDS}
    if type(settings["seed"]) is int:
        settings["seed"] = str(settings["seed"])
    settings["schema_version"] = payload.get("schema_version")
    settings["source"] = {
        field: source.get(field)
        for field in _SOURCE_FIELDS
        if source.get(field) is not None
    }
    refs = agent.get("secret_refs") or {}
    settings["agent"] = {
        "connector": agent.get("connector"),
        "mode": agent.get("mode"),
        "call_direction": agent.get("call_direction"),
        "config": _secret_safe(agent.get("config") or {}),
        "secret_refs": sorted(str(name) for name in refs),
        "secrets": sorted(
            str(name) for name, ref in refs.items() if not is_credential_file_ref(ref)
        ),
        "credential_files": [
            {"environment_name": str(name)}
            for name in sorted(
                name for name, ref in refs.items() if is_credential_file_ref(ref)
            )
        ],
    }
    # The only settings key that is not a record of how the environment was
    # built: the tool-call judge's switch, set through `PUT evaluations/tool-call/`.
    # Reported as `false`, not `null`, for an environment with no run test --
    # that's what such an environment would do if it ran.
    #
    # `job.run_test` costs no extra query here: `_selected_evals` already
    # touched it earlier in `environment_detail`, and Django caches the FK.
    settings["enable_tool_evaluation"] = bool(
        job.run_test.enable_tool_evaluation if job.run_test_id else False
    )
    settings["allow_production_scenarios"] = bool(
        job.workspace.allow_production_scenarios if job.workspace is not None else True
    )
    settings["workspace_id"] = str(job.workspace_id) if job.workspace_id else None
    return settings


def _world_section_with_surface(
    job: HostedHarnessJob,
    environment: Any,
    personas: list[dict[str, Any]],
    stores: Any,
    *,
    contract: dict[str, Any],
    rules: Any,
) -> dict[str, Any] | None:
    from simulate.services.browser_surface import (
        effective_surface_metadata,
        surface_summary_from_metadata,
    )
    from simulate.services.hosted_harness import stage_output_data

    base = _world_section(environment, personas, stores, contract=contract, rules=rules)
    surface = surface_summary_from_metadata(
        effective_surface_metadata(job.payload),
        contract if isinstance(contract, dict) else None,
        certification=stage_output_data(job, "cua_certification"),
        coverage=stage_output_data(job, "procedural_coverage"),
    )
    if surface is None:
        return base
    section = (
        dict(base)
        if isinstance(base, dict)
        else {
            "runtime": {},
            "personas": personas,
            "stores": stores if isinstance(stores, list) else [],
            "tables": [],
            "total_rows": 0,
        }
    )
    section["surface"] = surface
    return section


def update_environment_surface_sites(
    job: HostedHarnessJob,
    updates: dict[str, Any],
    *,
    user: Any = None,
) -> dict[str, Any] | None:
    """Atomically update editable Browser/CUA surface settings through the single strict validator.

    Routes allowed sites through ``browser_sites._in_one_form`` and writes canonical
    ``payload["browser"]["allowed_sites"]`` (clearing legacy site override keys), validates
    resolved sandbox egress before saving, and enforces ``assert_benchmark_mutable``.
    Leaves ``environment_version`` and its content hash untouched so cached bundles remain
    valid; prior runs preserve their own snapshot on their run payload for reruns.
    """
    from django.db import transaction
    from django.utils import timezone

    from simulate.services.browser_sites import _in_one_form, browser_sites_at_pin
    from simulate.services.browser_surface import (
        SurfaceValidationError,
        effective_surface_metadata,
        surface_summary_from_metadata,
        validate_surface_metadata,
    )
    from simulate.services.hosted_harness import HostedHarnessError
    from simulate.services.hosted_harness_gateway import (
        _known_simulator_egress_inputs,
        _resolved_egress_domains,
        _validate_resolved_egress_domains,
    )
    from simulate.services.hosted_sandbox import sandbox_egress_domain_limit
    from simulate.services.public_benchmarks import assert_benchmark_mutable

    with transaction.atomic():
        locked = HostedHarnessJob.no_workspace_objects.select_for_update().get(
            pk=job.pk
        )
        assert_benchmark_mutable(locked)

        payload = dict(locked.payload or {})
        existing_overrides = dict(payload.get("surface_overrides") or {})
        incoming = dict(updates)

        # Canonicalize allowed sites via the single strict browser_sites validator.
        canonical_sites: list[str] | None = None
        if "browser_allowed_sites" in incoming or "allowed_sites" in incoming:
            raw_sites = (
                incoming.pop("browser_allowed_sites")
                if "browser_allowed_sites" in incoming
                else incoming.pop("allowed_sites")
            )
            try:
                canonical_sites = _in_one_form(raw_sites)
            except HostedHarnessError as exc:
                raise SurfaceValidationError(
                    {"browser_allowed_sites": exc.message}
                ) from exc
            existing_overrides.pop("browser_allowed_sites", None)
            existing_overrides.pop("allowed_sites", None)
            browser_block = (
                dict(payload["browser"])
                if isinstance(payload.get("browser"), dict)
                else {}
            )
            browser_block["allowed_sites"] = canonical_sites
            payload["browser"] = browser_block
        else:
            canonical_sites = browser_sites_at_pin(payload)

        new_overrides = {**existing_overrides, **incoming}
        if new_overrides:
            payload["surface_overrides"] = new_overrides
        else:
            payload.pop("surface_overrides", None)

        merged = effective_surface_metadata(payload)
        validate_surface_metadata(merged, allowed_sites=canonical_sites)

        # Validate that the updated sites fit within the sandbox provider's egress limit.
        effective_sites = browser_sites_at_pin(payload)
        agent_block = payload.get("agent") or {}
        secret_refs = (
            agent_block.get("secret_refs") if isinstance(agent_block, dict) else None
        ) or {}
        target_inputs = {str(alias): "" for alias in secret_refs}
        try:
            resolved_domains = _resolved_egress_domains(
                payload,
                target_inputs,
                _known_simulator_egress_inputs(),
                None,
                browser_sites=effective_sites,
            )
            _validate_resolved_egress_domains(
                resolved_domains, max_domains=sandbox_egress_domain_limit()
            )
        except HostedHarnessError as exc:
            raise SurfaceValidationError(
                {"browser_allowed_sites": exc.message}
            ) from exc

        from simulate.services.browser_surface import has_live_sites
        from simulate.services.hosted_harness import authored_contract_data

        meta_block = (
            dict(payload["metadata"])
            if isinstance(payload.get("metadata"), dict)
            else {}
        )
        if has_live_sites(payload, authored_contract_data(locked), is_payload=True):
            meta_block["rl_blocked_reason"] = "live_site"
            payload["metadata"] = meta_block
        elif meta_block.get("rl_blocked_reason") == "live_site":
            meta_block.pop("rl_blocked_reason", None)
            payload["metadata"] = meta_block

        locked.payload = payload
        locked.content_updated_at = timezone.now()
        locked.save(update_fields=["payload", "content_updated_at", "updated_at"])

    detail = environment_detail(locked)
    world = detail.get("world") if isinstance(detail, dict) else None
    if isinstance(world, dict) and "surface" in world:
        surface = world["surface"]
        return surface if isinstance(surface, dict) else None
    from simulate.services.hosted_harness import stage_output_data

    return surface_summary_from_metadata(
        merged,
        certification=stage_output_data(locked, "cua_certification"),
        coverage=stage_output_data(locked, "procedural_coverage"),
    )
