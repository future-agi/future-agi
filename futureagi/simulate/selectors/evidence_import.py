"""Reads for an evidence import: which Observe project or dataset an
environment may take evidence from, and the bundle a person reviews before a
test is drafted from it.

An Observe or dataset bundle is read live on every view, cut to the import's
size budget. A transcript's is its stored text, cut and redacted when it was
added. The bundle says what each source holds and lacks, and what redaction
replaces before any of it becomes scenario text or seed data.
"""

from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass, replace
from datetime import datetime
from typing import Any, Literal, cast
from uuid import UUID

import structlog
from django.db.models import Count, OuterRef, Q, QuerySet, Subquery
from django.db.models.fields.json import KeyTextTransform

from model_hub.models.develop_dataset import Dataset
from simulate.models import EvidenceImport, EvidenceImportCase, HostedHarnessJob
from simulate.pydantic_schemas.agent_fix import FixEvidence
from simulate.pydantic_schemas.evidence_import import (
    DatasetColumns,
    ImportKind,
    RedactionMethod,
    StoredRedaction,
    StoredTranscript,
    StoredTurn,
)
from simulate.selectors.dataset_evidence import dataset_evidence, text_evidence
from simulate.utils.transcript_parse import ParsedTranscript, ParsedTurn
from tracer.models.project import Project
from tracer.models.trace_error_analysis import TraceErrorGroup
from tracer.selectors.observe_evidence import (
    Label,
    SourceEvidence,
    SourceKind,
    ToolCall,
    Turn,
    observe_evidence,
    traces_in_sessions,
)
from tracer.utils.pii_scrubber import (
    STRADDLE_CHARS,
    PiiFinding,
    cut_clear,
    find_pii,
    find_pii_basic,
    redact,
)

logger = structlog.get_logger(__name__)

# Sources an Error Feed issue's import or a transcript import may hold.
MAX_SOURCES = 20
# Sources one Observe or dataset import may hold: sessions, calls, traces or rows.
MAX_IMPORT_SOURCES = 2000
# Observe ids one read of what an environment already holds looks up; the rest
# are not looked up.
MAX_IMPORTED_IDS = 100
# Rows of a dataset one read of what an environment already holds lists: as
# many as an import's ids carry, so each fits a select-all's rows left out.
MAX_IMPORTED_ROWS = MAX_IMPORT_SOURCES
# The generated variants a ``variants`` import drafts of each source.
VARIANTS = (1, 2)
# Cases one import may hold: each source and, in a variants import, its variants.
MAX_IMPORT_CASES = MAX_IMPORT_SOURCES * (1 + len(VARIANTS))
# Cases one builder turn drafts, variants included: an import drafts in batches,
# one batch at a time.
DRAFT_BATCH = 20
# Characters of conversation text and tool inputs and outputs one import
# carries, shared equally by its sources. Redaction analyses every one of them
# on each read: about 45 microseconds a character on the shared dev box
# (8 vCPU, batched), so this keeps a read near 2.6 s.
MAX_IMPORT_CHARS = 60_000
# Safety margin kept past each transcript's share of MAX_IMPORT_CHARS before PII
# analysis so values near the cut boundary stay intact while bounding scanner input.
PRE_REDACT_MARGIN = STRADDLE_CHARS * 2
# Findings one bundle lists; the rest are counted.
MAX_FINDINGS = 1000
# The longest line of the evidence document a builder reads.
DOCUMENT_LINE_CHARS = 1000
# Unfinished imports an environment lists, newest first.
MAX_OPEN_IMPORTS = 50
# Cases a person still has to act on: draft, add, or retry by importing again
# (a blocked case). An import stays listed while it has one.
OPEN_CASE_STATUSES = (
    EvidenceImportCase.Status.PENDING,
    EvidenceImportCase.Status.QUEUED,
    EvidenceImportCase.Status.DRAFTED,
    EvidenceImportCase.Status.BLOCKED,
)

STATE_MISSING = (
    "Observe doesn't record the seed records the agent's tools read before the "
    "conversation. The draft labels what it assumes synthetic; add the real "
    "records to the scenario after drafting."
)
BASIC_REDACTION = (
    "Names and addresses were not checked. Emails, phone numbers, card and ID "
    "numbers, IP addresses and keys were redacted."
)
SOURCE_UNAVAILABLE = "The source was deleted or is no longer kept by Observe."
SOURCE_NOT_FOUND = "No retained session or call with this id in the project."
CUT_TO_FIT = "Cut to fit the import's size; the start is kept."
TRANSCRIPT_NO_TOOLS = "A transcript carries no tool calls."
TRANSCRIPT_NO_LABELS = "A transcript carries no labels."
TRANSCRIPT_STATE_MISSING = (
    "A transcript doesn't hold the seed records the agent's tools read before the "
    "conversation. The draft labels what it assumes synthetic; add the real "
    "records to the scenario after drafting."
)
ROW_UNAVAILABLE = "The row or its dataset was deleted."
READ_LATER = "Read when drafted."
READ_ON_OPEN = "Open the case to read its source."
# A blocked case whose source a later import of the environment brought in again:
# that import's case is the one to draft now.
RETRIED_LATER = "Retried in a later import."
ROW_NOT_FOUND = "No row with this id in the dataset."
ROW_NO_TOOLS = "A dataset row carries no tool calls."
ROW_NO_LABELS = "No label column was picked, or this row's label cells are empty."
ROW_STATE_MISSING = (
    "A dataset row doesn't hold the seed records the agent's tools read before the "
    "conversation. The draft labels what it assumes synthetic; add the real "
    "records to the scenario after drafting."
)
NO_EXPECTED = "Only a dataset's expected outcome column records one."
ROW_NO_EXPECTED = "No column was picked as the expected outcome, or it was deleted."
ROW_EXPECTED_EMPTY = "This row's expected outcome is empty."


# The bundle a person reviews, as EvidenceImportSerializer writes it.


@dataclass(frozen=True, kw_only=True)
class EvidencePart:
    """What one part of a source holds (present, partial, truncated, missing or
    unreadable), and why when it is not all there."""

    status: str
    reason: str = ""


@dataclass(frozen=True, kw_only=True)
class TranscriptPart(EvidencePart):
    turns: tuple[Turn, ...] = ()


@dataclass(frozen=True, kw_only=True)
class ToolCallsPart(EvidencePart):
    calls: tuple[ToolCall, ...] = ()


@dataclass(frozen=True, kw_only=True)
class LabelsPart(EvidencePart):
    labels: tuple[Label, ...] = ()


@dataclass(frozen=True, kw_only=True)
class ExpectedOutcomePart(EvidencePart):
    text: str = ""


@dataclass(frozen=True)
class ToolParts:
    tool_calls: ToolCallsPart
    tool_inputs: EvidencePart
    tool_outputs: EvidencePart


@dataclass(frozen=True)
class NewCheck:
    name: str
    what: str


@dataclass(frozen=True)
class DuplicateOf:
    """The case, in another import still kept, that a case repeats."""

    import_id: UUID
    case_id: UUID
    scenario_name: str


@dataclass(frozen=True)
class CaseBundle:
    id: UUID
    source_id: str
    name: str
    status: str
    reason: str
    source_available: bool
    scenario_key: str | None
    scenario_name: str
    new_checks: tuple[NewCheck, ...]
    changed_since_import: bool | None
    trace_ids: tuple[str, ...]
    started_at: datetime | None
    ended_at: datetime | None
    transcript: TranscriptPart
    tool_calls: ToolCallsPart
    tool_inputs: EvidencePart
    tool_outputs: EvidencePart
    starting_state: EvidencePart
    labels: LabelsPart
    expected_outcome: ExpectedOutcomePart
    also_from: int
    duplicate_of: DuplicateOf | None
    simulated: bool = False


@dataclass(frozen=True)
class RedactionFinding:
    case_id: UUID
    part: str
    index: int
    field: str
    entity: str
    start: int
    end: int
    value: str
    replacement: str


@dataclass(frozen=True)
class Redaction:
    method: RedactionMethod
    reason: str
    findings: tuple[RedactionFinding, ...]
    total: int


@dataclass(frozen=True)
class ImportBundle:
    id: UUID
    environment_id: UUID
    project_id: UUID | None
    dataset_id: UUID | None
    agent_version_id: UUID | None
    source_kind: str
    created_at: datetime
    drafting: bool
    simulated: bool
    production: bool
    cases: tuple[CaseBundle, ...]
    redaction: Redaction


def _environment_scope(environment: HostedHarnessJob) -> Q:
    """What the environment may take evidence from: its organization, and a
    workspace the environment's own scope reads, as Observe scopes a default
    workspace. Anything in another workspace is refused, so its data never
    lands where that workspace's people cannot see it."""
    workspace = environment.workspace
    if workspace is not None and not workspace.is_default:
        scope = Q(workspace=workspace)
    else:
        scope = Q(workspace__isnull=True) | Q(workspace__is_default=True)
        if workspace is not None:
            scope |= Q(workspace=workspace)
    return scope & Q(organization_id=environment.organization_id)


def evidence_project(
    projects: QuerySet[Project], environment: HostedHarnessJob, project_id
) -> Project | None:
    """The project among ``projects`` (those the caller may read) that the
    environment may take evidence from."""
    return projects.filter(_environment_scope(environment), id=project_id).first()


def evidence_dataset(
    datasets: QuerySet[Dataset], environment: HostedHarnessJob, dataset_id
) -> Dataset | None:
    """The dataset among ``datasets`` (those the caller may read) that the
    environment may take evidence from."""
    return datasets.filter(_environment_scope(environment), id=dataset_id).first()


def is_transcript(evidence_import: EvidenceImport) -> bool:
    """Whether the import's text is stored: it has no source to read again."""
    return evidence_import.source_kind == EvidenceImport.SourceKind.TRANSCRIPT


def is_dataset(evidence_import: EvidenceImport) -> bool:
    return evidence_import.source_kind == EvidenceImport.SourceKind.DATASET


def is_error_feed(evidence_import: EvidenceImport) -> bool:
    return evidence_import.source_kind == EvidenceImport.SourceKind.ERROR_FEED


def is_failing_case(evidence_import: EvidenceImport) -> bool:
    return evidence_import.source_kind == EvidenceImport.SourceKind.FAILING_CASE


def source_noun(source_kind: str) -> str:
    """What one source of ``source_kind`` is called to the builder."""
    if source_kind == EvidenceImport.SourceKind.DATASET:
        return "dataset row"
    if source_kind == EvidenceImport.SourceKind.ERROR_FEED:
        return "Error Feed trace"
    if source_kind == EvidenceImport.SourceKind.FAILING_CASE:
        return "failing case"
    return source_kind


def is_declared(evidence_import: EvidenceImport) -> bool:
    """Whether the person said where the evidence comes from: transcripts and
    dataset rows. An Observe import's provenance is its project's."""
    return is_transcript(evidence_import) or is_dataset(evidence_import)


def is_simulated(evidence_import: EvidenceImport) -> bool:
    """Whether the import's sources come from a simulation agent's own project:
    our simulated conversations, never production evidence. The Simulator source
    alone does not say so: a voice provider's project (Vapi, Retell) carries it
    and holds the agent's real calls. Transcripts and dataset rows have no
    project."""
    if is_failing_case(evidence_import):
        return True
    project = evidence_import.project
    return project is not None and project.simulation_agent_id is not None


def is_production(evidence_import: EvidenceImport) -> bool:
    """Whether the import is production evidence: an Observe project's that is
    not a simulation agent's, or transcripts or dataset rows the person said
    come from production."""
    if is_failing_case(evidence_import):
        return False
    if is_declared(evidence_import):
        return evidence_import.declared_production
    return not is_simulated(evidence_import)


def is_call_simulated(
    evidence_import: EvidenceImport, source: SourceEvidence | None
) -> bool:
    """Whether a single imported source is simulated, combining import-level
    provenance with per-call provenance for voice provider Observe projects."""
    if is_simulated(evidence_import):
        return True
    sim = getattr(source, "simulated", None)
    if sim is not None:
        return bool(sim)
    return False


def environment_evidence_import(
    environment: HostedHarnessJob, import_id
) -> EvidenceImport | None:
    return (
        EvidenceImport.no_workspace_objects.filter(
            environment=environment, id=import_id, deleted=False
        )
        .select_related("project", "dataset")
        .prefetch_related("cases")
        .first()
    )


OpenStatus = Literal["drafting", "blocked", "partly_added", "drafted", "waiting"]


@dataclass(frozen=True)
class OpenEvidenceImport:
    """One import a person can still finish, as the Draft imports list shows it."""

    id: UUID
    source_kind: str
    # The project's or dataset's name, else the first transcript's (redacted).
    source_name: str | None
    # A transcript's text is stored, so it never goes missing.
    source_available: bool
    case_count: int
    added_count: int
    drafted_count: int
    queued_count: int
    status: OpenStatus
    created_at: datetime
    can_discard: bool


def open_evidence_imports(
    environment: HostedHarnessJob,
    *,
    readable: frozenset[str] | None = None,
    traces: SessionTraces | None = None,
) -> list[OpenEvidenceImport]:
    """The environment's imports a person can still finish, newest first: those
    with a case to draft, add or retry, or being drafted. An Error Feed issue's
    import is finished on its epoch's page, so it is not listed. Read from what the
    import stores only: no source is read again and nothing is redacted (for a coding
    agent, Observe may be asked which session an imported call or trace is in, as
    unreadable_case_ids does). ``readable``: for a coding agent, as import_bundle;
    which imports are listed, and their counts, statuses and names, leave out the
    cases it may not read (readable_import_cases). A transcript import is named to it only by a case added
    to the suite: listing marks no case as shown (import_readable), so a waiting
    case's name stays unread until it reads the import. ``traces``: what Observe
    said this request, as tied_case_ids."""
    hidden = (
        unreadable_case_ids(environment.id, readable, traces=traces)
        if readable is not None
        else frozenset()
    )
    counted = _shown_cases(hidden, "cases__")
    named = _shown_cases(hidden)
    if readable is not None:
        named &= Q(status=EvidenceImportCase.Status.ADDED)
    imports = (
        EvidenceImport.no_workspace_objects.filter(
            environment=environment, deleted=False, source_issue__isnull=True
        )
        .annotate(
            case_count=Count("cases", filter=counted),
            open_count=Count(
                "cases", filter=Q(cases__status__in=OPEN_CASE_STATUSES) & counted
            ),
            added_count=Count(
                "cases",
                filter=Q(cases__status=EvidenceImportCase.Status.ADDED) & counted,
            ),
            drafted_count=Count(
                "cases",
                filter=Q(cases__status=EvidenceImportCase.Status.DRAFTED) & counted,
            ),
            pending_count=Count(
                "cases",
                filter=Q(cases__status=EvidenceImportCase.Status.PENDING) & counted,
            ),
            queued_count=Count(
                "cases",
                filter=Q(cases__status=EvidenceImportCase.Status.QUEUED) & counted,
            ),
            # The first transcript's name, as the person gave it (redacted).
            transcript_name=Subquery(
                EvidenceImportCase.no_workspace_objects.filter(
                    named, evidence_import=OuterRef("pk")
                )
                .order_by("position")
                .annotate(given=KeyTextTransform("name", "transcript"))
                .values("given")[:1]
            ),
        )
        .filter(Q(open_count__gt=0) | Q(drafting_job__isnull=False))
        .select_related("project", "dataset")
        .order_by("-created_at")[:MAX_OPEN_IMPORTS]
    )
    return [
        OpenEvidenceImport(
            id=one.id,
            source_kind=one.source_kind,
            source_name=source.name
            if (source := one.project or one.dataset)
            else (
                "Failing cases"
                if one.source_kind == EvidenceImport.SourceKind.FAILING_CASE
                else one.transcript_name or None
            ),
            source_available=source is None or not source.deleted,
            case_count=one.case_count,
            added_count=one.added_count,
            drafted_count=one.drafted_count,
            queued_count=one.queued_count,
            status=_open_status(one),
            created_at=one.created_at,
            can_discard=one.drafting_job_id is None,
        )
        for one in imports
    ]


def _shown_cases(hidden: frozenset[UUID], prefix: str = "") -> Q:
    """The cases a reader may read: every case but ``hidden``, those a coding agent
    may not read (unreadable_case_ids). ``prefix`` is the path to the case."""
    if not hidden:
        return Q()
    return ~Q(**{f"{prefix}id__in": hidden})


def _open_status(evidence_import) -> OpenStatus:
    if evidence_import.drafting_job_id is not None or evidence_import.queued_count:
        return "drafting"
    # Listed, yet nothing to draft or add: only blocked cases are left.
    if not evidence_import.pending_count and not evidence_import.drafted_count:
        return "blocked"
    if evidence_import.added_count:
        return "partly_added"
    if evidence_import.drafted_count:
        return "drafted"
    return "waiting"


def evidence_origins(environment: HostedHarnessJob, scenario_keys) -> list[FixEvidence]:
    """The evidence imports of ``environment`` that added any of ``scenario_keys`` to its
    suite, oldest first, each with those cases' sources in import order. A case
    another import repeated counts that import's source too, under the scenario
    it became. A scenario no import added has no origin."""
    added = Q(
        status=EvidenceImportCase.Status.ADDED,
        scenario_key__in=list(scenario_keys),
    )
    repeated = Q(
        status=EvidenceImportCase.Status.DUPLICATE,
        duplicate_of__status=EvidenceImportCase.Status.ADDED,
        duplicate_of__scenario_key__in=list(scenario_keys),
    )
    # A case a person merged into another counts as one more source of it.
    merged = Q(
        status=EvidenceImportCase.Status.MERGED,
        merged_into__status=EvidenceImportCase.Status.ADDED,
        merged_into__scenario_key__in=list(scenario_keys),
    )
    cases = (
        EvidenceImportCase.no_workspace_objects.filter(
            added | repeated | merged,
            evidence_import__environment=environment,
            evidence_import__deleted=False,
        )
        .select_related("evidence_import", "duplicate_of", "merged_into")
        .order_by("evidence_import__created_at", "position", "variant")
    )
    origins: dict[str, FixEvidence] = {}
    for case in cases:
        original = (
            case.merged_into
            if case.status == EvidenceImportCase.Status.MERGED
            else case.duplicate_of
        )
        scenario_key = (
            original.scenario_key
            if case.status != EvidenceImportCase.Status.ADDED and original
            else case.scenario_key
        )
        origin = origins.setdefault(
            str(case.evidence_import_id),
            FixEvidence(
                import_id=str(case.evidence_import_id),
                source_kind=_import_kind(case.evidence_import),
                source_ids=[],
                scenario_keys=[],
            ),
        )
        origin.source_ids.append(case.source_id)
        origin.scenario_keys.append(scenario_key)
    return list(origins.values())


def scenario_provenance(
    environment: HostedHarnessJob, scenario_keys
) -> dict[str, dict[str, object]]:
    """Batched provenance badge data per scenario key for the Scenarios table
    and suite members list."""
    from simulate.selectors.agent_fix_issue import live_issue

    keys = [str(k) for k in scenario_keys if k]
    if not keys:
        return {}
    added = Q(
        status=EvidenceImportCase.Status.ADDED,
        scenario_key__in=keys,
    )
    repeated = Q(
        status=EvidenceImportCase.Status.DUPLICATE,
        duplicate_of__status=EvidenceImportCase.Status.ADDED,
        duplicate_of__scenario_key__in=keys,
    )
    merged = Q(
        status=EvidenceImportCase.Status.MERGED,
        merged_into__status=EvidenceImportCase.Status.ADDED,
        merged_into__scenario_key__in=keys,
    )
    cases = list(
        EvidenceImportCase.no_workspace_objects.filter(
            added | repeated | merged,
            evidence_import__environment=environment,
            evidence_import__deleted=False,
        )
        .select_related(
            "evidence_import",
            "evidence_import__source_issue",
            "duplicate_of",
            "merged_into",
        )
        .order_by("evidence_import__created_at", "position", "variant")
    )
    case_issue_ids = {c.source_issue_id for c in cases if c.source_issue_id}
    case_issues: dict[UUID, TraceErrorGroup] = (
        TraceErrorGroup.all_objects.select_related("project").in_bulk(case_issue_ids)
        if case_issue_ids
        else {}
    )
    live_issues: dict[UUID, Any] = {}
    run_ids = {c.source_run_id for c in cases if c.source_run_id}
    run_numbers: dict[UUID, int] = {}
    if run_ids:
        from simulate.models import TestExecution
        from simulate.selectors.runs import user_executions

        run_numbers = dict(
            TestExecution.no_workspace_objects.filter(id__in=run_ids)
            .annotate(
                run_number=Subquery(
                    user_executions()
                    .filter(
                        run_test=OuterRef("run_test"),
                        created_at__lte=OuterRef("created_at"),
                    )
                    .values("run_test")
                    .annotate(total=Count("id"))
                    .values("total")
                )
            )
            .values_list("id", "run_number")
        )

    provenance: dict[str, dict[str, object]] = {}
    for case in cases:
        original = (
            case.merged_into
            if case.status == EvidenceImportCase.Status.MERGED
            else case.duplicate_of
        )
        key = (
            original.scenario_key
            if case.status != EvidenceImportCase.Status.ADDED and original
            else case.scenario_key
        )
        if not key:
            continue
        entry = provenance.get(key)
        if entry is None:
            raw_issue = (
                case_issues.get(case.source_issue_id) if case.source_issue_id else None
            ) or case.evidence_import.source_issue
            resolved_issue = None
            if raw_issue is not None:
                if raw_issue.id not in live_issues:
                    live_issues[raw_issue.id] = live_issue(raw_issue)
                resolved_issue = live_issues[raw_issue.id]
            source_kind = case.evidence_import.source_kind
            if resolved_issue is not None and source_kind in (
                EvidenceImport.SourceKind.SESSION,
                EvidenceImport.SourceKind.CALL,
                EvidenceImport.SourceKind.TRACE,
            ):
                source_kind = EvidenceImport.SourceKind.ERROR_FEED
            entry = {
                "source_kind": source_kind,
                "import_id": str(case.evidence_import_id),
                "issue_cluster_id": getattr(resolved_issue, "cluster_id", None),
                "issue_project_id": (
                    str(resolved_issue.project_id)
                    if resolved_issue is not None
                    and getattr(resolved_issue, "project_id", None)
                    else (
                        str(case.evidence_import.project_id)
                        if case.evidence_import.project_id
                        else None
                    )
                ),
                "issue_title": getattr(resolved_issue, "title", None),
                "run_id": str(case.source_run_id) if case.source_run_id else None,
                "run_number": (
                    run_numbers.get(case.source_run_id) if case.source_run_id else None
                ),
                "parent_scenario_key": case.source_scenario_key or None,
                "source_ids": [],
            }
            provenance[key] = entry
        source_ids = cast(list[str], entry["source_ids"])
        if case.source_id and case.source_id not in source_ids:
            source_ids.append(case.source_id)
    return provenance


def import_evidence(
    project: Project,
    source_kind: SourceKind,
    source_ids: list[str],
    *,
    shared_by: int | None = None,
) -> dict[str, SourceEvidence]:
    """What Observe holds now for ``source_ids``, each source cut to its equal
    share of the import's budget, split ``shared_by`` ways (by default, among
    ``source_ids``). Nothing, once the project is deleted."""
    if project.deleted:
        return {}
    try:
        found = observe_evidence(project, source_kind, source_ids)
    except Exception as exc:  # noqa: BLE001 - the session reader also resolves remaps
        if source_kind != "session":
            raise
        from simulate.services.hosted_harness import HostedHarnessError
        from tracer.services.clickhouse.v2.trajectory_hydration import (
            TrajectoryHydrationUnavailable,
        )

        if isinstance(exc, TrajectoryHydrationUnavailable):
            raise
        logger.exception("evidence_sessions_unreadable", project_id=str(project.id))
        raise HostedHarnessError(
            "evidence_sources_unreadable",
            "Could not read sessions from Observe; try again",
            status_code=503,
        ) from exc
    return _shared(found, shared_by or len(source_ids))


def import_rows(
    dataset: Dataset,
    columns: DatasetColumns,
    row_ids: list[str],
    *,
    shared_by: int | None = None,
) -> dict[str, SourceEvidence]:
    """What ``dataset`` holds now for ``row_ids``, each row cut to its equal
    share of the import's budget, split as ``import_evidence`` splits it.
    Nothing, once the dataset is deleted."""
    if dataset.deleted:
        return {}
    return _shared(
        dataset_evidence(dataset, columns, row_ids), shared_by or len(row_ids)
    )


def _live_dataset(evidence_import: EvidenceImport) -> Dataset | None:
    """The import's dataset if it is still live and within the environment's
    current organization and workspace scope."""
    if evidence_import.dataset_id is None:
        return None
    return evidence_dataset(
        Dataset.no_workspace_objects.filter(deleted=False),
        evidence_import.environment,
        evidence_import.dataset_id,
    )


def _shared(found: dict[str, SourceEvidence], ways: int) -> dict[str, SourceEvidence]:
    share = MAX_IMPORT_CHARS // max(1, ways)
    return {
        source_id: _within(evidence, share) for source_id, evidence in found.items()
    }


def import_columns(evidence_import: EvidenceImport) -> DatasetColumns | None:
    """The columns a dataset import reads its rows through."""
    if evidence_import.dataset_columns is None:
        return None
    return DatasetColumns.model_validate(evidence_import.dataset_columns)


def evidence_parts(
    evidence_import: EvidenceImport, evidence: SourceEvidence
) -> dict[str, dict[str, str]]:
    """What each part of a source held when it was read, as the review's
    evidence table names it (``EvidenceImportCase.parts``)."""
    if is_transcript(evidence_import):
        tools, state = (
            _tools_as("missing", TRANSCRIPT_NO_TOOLS),
            TRANSCRIPT_STATE_MISSING,
        )
    elif is_dataset(evidence_import):
        tools, state = _tools_as("missing", ROW_NO_TOOLS), ROW_STATE_MISSING
    else:
        tools, state = _tools(evidence), STATE_MISSING
    parts = {
        "transcript": _turns_part(evidence),
        "tool_calls": tools.tool_calls,
        "tool_inputs": tools.tool_inputs,
        "tool_outputs": tools.tool_outputs,
        "starting_state": EvidencePart(status="missing", reason=state),
    }
    return {
        name: {"status": part.status, "reason": part.reason}
        for name, part in parts.items()
    }


def share_ways(evidence_import: EvidenceImport) -> int:
    """How many ways the import's budget is split for each source, whenever it
    is read: among its sources, at most one batch of them. Fixed for the
    import, so a source read again keeps the share its fingerprint was taken at."""
    if is_failing_case(evidence_import):
        sources = len({case.source_id for case in evidence_import.cases.all()})
    else:
        sources = sum(1 for case in evidence_import.cases.all() if case.variant == 0)
    return max(1, min(sources, DRAFT_BATCH))


def current_evidence(
    evidence_import: EvidenceImport, cases: list[EvidenceImportCase]
) -> dict[str, SourceEvidence]:
    """What each case's source holds now: Observe or the dataset read again,
    failing-run transcripts, or a transcript's stored text."""
    if is_transcript(evidence_import):
        return {
            case.source_id: found
            for case in cases
            if (found := _stored_evidence(case)) is not None
        }
    if is_failing_case(evidence_import):
        from simulate.selectors.failing_case_evidence import failing_case_evidence

        return _shared(failing_case_evidence(cases), share_ways(evidence_import))
    source_ids = list(dict.fromkeys(case.source_id for case in cases))
    shared_by = share_ways(evidence_import)
    if is_dataset(evidence_import):
        columns = import_columns(evidence_import)
        dataset = _live_dataset(evidence_import)
        if dataset is None or columns is None:
            return {}
        return import_rows(dataset, columns, source_ids, shared_by=shared_by)
    if evidence_import.project is None:
        return {}
    if is_error_feed(evidence_import):
        grouped_ids: dict[SourceKind, list[str]] = {}
        for case in cases:
            unit = cast(
                SourceKind,
                case.source_unit
                if case.source_unit in ("session", "call", "trace")
                else "trace",
            )
            grouped_ids.setdefault(unit, [])
            if case.source_id not in grouped_ids[unit]:
                grouped_ids[unit].append(case.source_id)
        merged: dict[str, SourceEvidence] = {}
        for unit, unit_ids in grouped_ids.items():
            merged.update(
                import_evidence(
                    evidence_import.project, unit, unit_ids, shared_by=shared_by
                )
            )
        return merged
    return import_evidence(
        evidence_import.project,
        _observe_kind(evidence_import),
        source_ids,
        shared_by=shared_by,
    )


def stored_transcripts(
    named: list[tuple[str, ParsedTranscript]],
) -> tuple[list[StoredTranscript], StoredRedaction]:
    """Named transcripts as an import stores them: each transcript is pre-trimmed
    at whitespace boundaries to its share of the import's budget plus a safety
    margin before PII analysis, every value redaction finds in the text and name
    is replaced with its token, and each transcript is then finalized to its exact
    equal share. Nothing unredacted is returned."""
    share = MAX_IMPORT_CHARS // max(1, len(named))
    budgeted = [(name, *_pre_cut_transcript(parsed, share)) for name, parsed in named]
    texts = [name for name, *_ in budgeted] + [
        turn.text for _, parsed, _, _ in budgeted for turn in parsed.turns
    ]
    found, method, reason = _analysed(texts)
    redacted = iter(
        [redact(text, hits) for text, hits in zip(texts, found, strict=True)]
    )
    names = [next(redacted) for _ in budgeted]
    clean = [
        (
            replace(
                parsed,
                turns=tuple(
                    replace(turn, text=next(redacted)) for turn in parsed.turns
                ),
            ),
            pre_truncated,
            pre_omitted,
        )
        for _, parsed, pre_truncated, pre_omitted in budgeted
    ]
    cut = [_cut_transcript(parsed, share) for parsed, _, _ in clean]
    stored = [
        StoredTranscript(
            name=name,
            turns=[
                StoredTurn(role=turn.role, text=turn.text, truncated=turn.truncated)
                for turn in source.turns
            ],
            turns_truncated=source.turns_truncated or pre_truncated,
            turns_omitted=source.turns_omitted + pre_omitted,
            left_out=parsed.left_out,
        )
        for name, source, (parsed, pre_truncated, pre_omitted) in zip(
            names, cut, clean, strict=True
        )
    ]
    total = sum(len(hits) for hits in found)
    return stored, StoredRedaction(method=method, reason=reason, total=total)


def _trim_to_whitespace(text: str, limit: int) -> str:
    """Cut ``text`` to at most ``limit`` characters at a whitespace boundary so
    no token at the cut point is split before PII redaction."""
    if len(text) <= limit:
        return text
    if limit <= 0:
        return ""
    prefix = text[:limit]
    if text[limit].isspace():
        return prefix.rstrip()
    trimmed = _to_whitespace(prefix)
    return trimmed or prefix


def _pre_cut_transcript(
    parsed: ParsedTranscript, share: int
) -> tuple[ParsedTranscript, bool, int]:
    """Trim ``parsed`` to ``share + PRE_REDACT_MARGIN`` characters at whitespace
    boundaries (preserving head and tail turns like ``_cut_turns``) before PII
    analysis. Small transcripts within the budget are returned unchanged."""
    budget = share + PRE_REDACT_MARGIN
    turns = parsed.turns
    if sum(len(turn.text) for turn in turns) <= budget:
        return parsed, False, 0
    if len(turns) == 1:
        trimmed = _trim_to_whitespace(turns[0].text, budget)
        return replace(parsed, turns=(replace(turns[0], text=trimmed),)), True, 0
    tail_room = budget // 2
    tail: list[ParsedTurn] = []
    end = len(turns)
    while end > 0 and tail_room > 0:
        turn = turns[end - 1]
        if len(turn.text) > tail_room:
            if not tail:
                tail.append(
                    replace(turn, text=_trim_to_whitespace(turn.text, tail_room))
                )
                tail_room, end = 0, end - 1
            break
        tail.append(turn)
        tail_room -= len(turn.text)
        end -= 1
    head_room = budget - budget // 2 + tail_room
    head: list[ParsedTurn] = []
    start = 0
    while start < end and head_room > 0:
        turn = turns[start]
        if len(turn.text) > head_room:
            trimmed = _trim_to_whitespace(turn.text, head_room)
            if trimmed:
                head.append(replace(turn, text=trimmed))
            head_room = 0
            start += 1
            break
        head.append(turn)
        head_room -= len(turn.text)
        start += 1
    omitted = max(0, end - start)
    return replace(parsed, turns=tuple(head + tail[::-1])), True, omitted


def _cut_transcript(parsed: ParsedTranscript, chars: int) -> SourceEvidence:
    """A parsed transcript cut as Observe evidence is: each turn to TURN_CHARS,
    MAX_TURNS turns (the first and last halves), then ``chars`` characters. A
    cut turn ends at its last whitespace, so no redaction token is left in two
    pieces."""
    cut = _within(text_evidence("", parsed), chars)
    return replace(
        cut,
        turns=tuple(
            replace(turn, text=_to_whitespace(turn.text)) if turn.truncated else turn
            for turn in cut.turns
        ),
    )


def _to_whitespace(text: str) -> str:
    """A cut text ended at its last whitespace; empty when it has none."""
    end = max(text.rfind(space) for space in " \t\r\n")
    return text[:end].rstrip() if end > 0 else ""


def _stored(case: EvidenceImportCase) -> StoredTranscript | None:
    return (
        StoredTranscript.model_validate(case.transcript)
        if case.transcript is not None
        else None
    )


def _stored_evidence(case: EvidenceImportCase) -> SourceEvidence | None:
    stored = _stored(case)
    if stored is None:
        return None
    return transcript_evidence(stored, case.source_id)


def transcript_evidence(stored: StoredTranscript, source_id: str) -> SourceEvidence:
    """A stored transcript as evidence: its turns, and no tool calls or labels."""
    return SourceEvidence(
        source_id=source_id,
        trace_ids=(),
        started_at=None,
        ended_at=None,
        turns=tuple(
            Turn(turn.role, turn.text, turn.truncated, "", None)
            for turn in stored.turns
        ),
        turns_truncated=stored.turns_truncated,
        turns_omitted=stored.turns_omitted,
        transcript_unreadable=False,
        tool_calls=(),
        tool_calls_truncated=False,
        labels=(),
    )


def evidence_digest(evidence: SourceEvidence) -> str:
    """A fingerprint of what a source holds, to tell later whether it changed;
    blank when part of it could not be read, since then nobody can tell."""
    if evidence.tool_calls is None or evidence.transcript_unreadable:
        return ""
    held = asdict(evidence)
    # A source with no expected outcome, as every Observe one, is fingerprinted as
    # it was before dataset rows brought one, so its stored fingerprint still holds.
    if held["expected"] is None and not held["expected_truncated"]:
        del held["expected"], held["expected_truncated"]
    # Provenance classification is metadata about how a call was generated, not
    # part of the source content; excluding it keeps pre-#14598 stored digests valid.
    held.pop("simulated", None)
    held.pop("session_id", None)
    body = json.dumps(held, sort_keys=True, default=str)
    return hashlib.sha256(body.encode()).hexdigest()


def content_digest(evidence: SourceEvidence) -> str:
    """A fingerprint of the case a source holds: its turns, tool calls and expected
    outcome, without ids or times, so two sources holding the same conversation
    match. Taken on the evidence as the import cut it, in one form for every
    source kind: each text redacted and its whitespace collapsed, since a
    transcript is stored redacted while Observe and a dataset row are read raw.
    Blank when part of it could not be read or it holds no turn, since then
    nobody can tell."""
    if (
        evidence.tool_calls is None
        or evidence.transcript_unreadable
        or not evidence.turns
    ):
        return ""
    turns = [turn.text for turn in evidence.turns]
    calls = [
        _as_text(part)
        for call in evidence.tool_calls
        for part in (call.error or "", call.input, call.output)
    ]
    expected = [] if evidence.expected is None else [evidence.expected]
    texts = [
        " ".join(text.split()) for text in redacted_texts(turns + calls + expected)
    ]
    said, done = texts[: len(turns)], texts[len(turns) : len(turns) + len(calls)]
    body = json.dumps(
        {
            "turns": [
                [turn.role, text]
                for turn, text in zip(evidence.turns, said, strict=True)
            ],
            "tool_calls": [
                [call.name, call.failed, *done[3 * n : 3 * n + 3]]
                for n, call in enumerate(evidence.tool_calls)
            ],
            "expected": texts[-1] if expected else None,
        },
        sort_keys=True,
    )
    return hashlib.sha256(body.encode()).hexdigest()


def _as_text(value: object) -> str:
    return (
        value
        if isinstance(value, str)
        else json.dumps(value, sort_keys=True, default=str)
    )


def redacted_texts(texts: list[str]) -> list[str]:
    """Each text with every value redaction finds replaced with its token."""
    if not texts:
        return []
    found, _method, _reason = _analysed(texts)
    return [redact(text, hits) for text, hits in zip(texts, found, strict=True)]


def _batch_read_cases(
    cases: list[EvidenceImportCase],
) -> tuple[list[EvidenceImportCase], set[str]]:
    """Read cases limited to at most DRAFT_BATCH unique sources, and the
    source ids left unread for this bundle because they fall past that cap."""
    picked: list[EvidenceImportCase] = []
    loaded_ids: set[str] = set()
    deferred_ids: set[str] = set()
    for case in cases:
        if case.parts is None or case.status == EvidenceImportCase.Status.UNAVAILABLE:
            continue
        if case.source_id in loaded_ids:
            picked.append(case)
        elif len(loaded_ids) < DRAFT_BATCH:
            loaded_ids.add(case.source_id)
            picked.append(case)
        else:
            deferred_ids.add(case.source_id)
    return picked, deferred_ids


def import_bundle(
    evidence_import: EvidenceImport,
    evidence: dict[str, SourceEvidence] | None = None,
    *,
    readable: frozenset[str] | None = None,
    traces: SessionTraces | None = None,
    redacted: bool = False,
) -> ImportBundle:
    """The import as the review shows it. ``evidence`` is what its sources hold
    now (``current_evidence``); it is read when not given. A case repeating another
    of this import is left out: that one is proposed, and counts it as a source.
    ``readable``: for a coding agent, the environment's cases it may read
    (agent_fix_outside.cases_readable). A case added to the suite as any other
    scenario is left out, with every case holding the same evidence
    (readable_import_cases). Any other case not added yet is no scenario of the
    environment, so it stays. ``traces``: what Observe said this request, as
    tied_case_ids. ``redacted``: every text with its personal data and keys
    replaced, and the values redaction found not listed, as for a coding agent;
    otherwise a person reviews what redaction would replace."""
    every = list(evidence_import.cases.all())
    own = {case.id for case in every}
    cases = readable_import_cases(
        evidence_import,
        [case for case in every if case.duplicate_of_id not in own],
        readable,
        traces=traces,
    )
    also, repeated = _provenance(cases)
    deferred_ids: set[str] = set()
    current: dict[str, SourceEvidence | None]
    if evidence is None:
        # A source not read yet is read when its batch drafts, never here.
        # At most one batch of unique sources is read per bundle so large
        # imports stay within MAX_IMPORT_CHARS.
        batch, deferred_ids = _batch_read_cases(cases)
        evidence = {}
        if batch:
            evidence = current_evidence(evidence_import, batch)
        current = {case.source_id: evidence.get(case.source_id) for case in batch}
    else:
        # A source the import found nothing for stays unavailable: it was frozen so.
        # Cap at DRAFT_BATCH unique sources so redaction stays within MAX_IMPORT_CHARS.
        current = {}
        for case in cases:
            if (
                case.status == EvidenceImportCase.Status.UNAVAILABLE
                or case.source_id in current
            ):
                continue
            found = evidence.get(case.source_id)
            if found is None:
                continue
            if len(current) < DRAFT_BATCH:
                current[case.source_id] = found
            else:
                deferred_ids.add(case.source_id)
    transcript = is_transcript(evidence_import)
    case_bundles = tuple(
        _case(
            case,
            current.get(case.source_id),
            evidence_import.source_kind,
            _stored(case) if transcript else None,
            name=_row_name(evidence_import, case)
            if is_dataset(evidence_import)
            else "",
            also_from=also.get(case.id, 0),
            duplicate_of=(
                repeated.get(case.duplicate_of_id) if case.duplicate_of_id else None
            ),
            deferred=case.parts is not None and case.source_id in deferred_ids,
            simulated=is_call_simulated(evidence_import, current.get(case.source_id)),
        )
        for case in cases
    )
    if transcript:
        redaction = _stored_redaction(evidence_import)
    else:
        by_slot, method, reason = _analysed_sources(cases, current)
        redaction = _redaction_from_analysis(cases, current, by_slot, method, reason)
        if redacted or readable is not None:
            case_bundles = tuple(
                _redact_case_bundle(bundle, bundle.source_id, by_slot)
                for bundle in case_bundles
            )
            redaction = Redaction(
                method=redaction.method,
                reason=redaction.reason,
                findings=(),
                total=redaction.total,
            )
    return ImportBundle(
        id=evidence_import.id,
        environment_id=evidence_import.environment_id,
        project_id=evidence_import.project_id,
        dataset_id=evidence_import.dataset_id,
        agent_version_id=evidence_import.agent_version_id,
        source_kind=evidence_import.source_kind,
        created_at=evidence_import.created_at,
        drafting=evidence_import.drafting_job_id is not None,
        simulated=(
            all(bundle.simulated for bundle in case_bundles)
            if (
                evidence_import.source_kind == EvidenceImport.SourceKind.CALL
                and not is_simulated(evidence_import)
                and case_bundles
            )
            else is_simulated(evidence_import)
        ),
        production=(
            any(not bundle.simulated for bundle in case_bundles)
            if (
                evidence_import.source_kind == EvidenceImport.SourceKind.CALL
                and not is_simulated(evidence_import)
                and case_bundles
            )
            else is_production(evidence_import)
        ),
        cases=case_bundles,
        redaction=redaction,
    )


def readable_import_cases(
    evidence_import: EvidenceImport,
    cases: list[EvidenceImportCase],
    readable: frozenset[str] | None,
    *,
    traces: SessionTraces | None = None,
) -> list[EvidenceImportCase]:
    """``cases`` of ``evidence_import`` as their reader may read them (``readable``,
    as import_bundle): every one, or for a coding agent each but those it may not
    read (unreadable_case_ids). ``traces``: as tied_case_ids."""
    if readable is None:
        return cases
    hidden = unreadable_case_ids(
        evidence_import.environment_id, readable, traces=traces
    )
    return [case for case in cases if case.id not in hidden]


def unreadable_case_ids(
    environment_id,
    readable: frozenset[str],
    *,
    traces: SessionTraces | None = None,
) -> frozenset[UUID]:
    """The environment's cases a coding agent may not read: each added to the suite
    as a scenario outside ``readable``, each made from a failing scenario outside it,
    and every case holding the same evidence as one of those (tied_case_ids, with
    ``traces``)."""
    return tied_case_ids(
        environment_id,
        EvidenceImportCase.no_workspace_objects.filter(
            evidence_import__environment_id=environment_id,
        ).filter(
            (Q(status=EvidenceImportCase.Status.ADDED) & ~Q(scenario_key__in=readable))
            | (~Q(source_scenario_key="") & ~Q(source_scenario_key__in=readable))
        ),
        traces=traces,
    )


# What a case is read as when following what ties it to other cases.
_TIE_FIELDS = (
    "id",
    "variant_of_id",
    "duplicate_of_id",
    "source_id",
    "content_digest",
    "evidence_import__source_kind",
    "evidence_import__project_id",
    "evidence_import__dataset_id",
    "source_run_id",
    "source_unit",
)


def tied_case_ids(
    environment_id,
    cases: QuerySet[EvidenceImportCase],
    *,
    apart: frozenset[UUID] = frozenset(),
    traces: SessionTraces | None = None,
) -> frozenset[UUID]:
    """``cases`` and every case holding the same evidence as one of them, followed
    case by case until no further case is found:

    - a case repeating it (``duplicate_of``), and the case it repeats: both hold the
      same source or conversation;
    - a case merged into it (``merged_into``): it is one more source of that case;
    - the other cases of its source in its import: a source and its generated
      variants (``variant_of``), which share its source id, reference and stored
      transcript;
    - any case of the environment with the same source (its import's kind, project
      or dataset, and source id) or the same conversation (a content digest), as an
      import tells a repeat, whatever its status or variant and however stale its
      fingerprint: an import does not link every such case, so no stored link is
      needed;
    - any Observe case of the environment reading one of its traces under another
      kind, whatever its status: a session's case, and the case of a call or trace
      in that session imported on its own (SessionTraces). Neither names the
      other's source, and their digests differ.

    Never passes through a case in ``apart``. Read from the database, so a case the
    caller leaves out of its own list is still followed. Observe resolves session
    aliases, and supplements stored pairs when both kinds exist in a project. Refused (503) when Observe cannot say: a smaller
    set would let a read show a case it should hide. ``traces``: what Observe said
    earlier in the same request, for this environment; a project it was asked about
    is not asked again. A call that marks or stores anything asks it first
    (agent_fix_outside.import_readable), so a refusal leaves nothing behind; a stop
    is stored first, and a refusal then marks nothing."""
    found = list(cases.exclude(id__in=apart).values_list(*_TIE_FIELDS))
    tied: set[UUID] = set()
    if traces is None:
        traces = SessionTraces(environment_id)
    while found:
        ids = {row[0] for row in found}
        tied |= ids
        sources = {variant_of_id or case_id for case_id, variant_of_id, *_ in found}
        repeated = {row[2] for row in found if row[2]}
        links = (
            Q(duplicate_of_id__in=ids)
            | Q(merged_into_id__in=ids)
            | Q(id__in=sources | repeated)
            | Q(variant_of_id__in=sources)
        )
        same = _same_evidence(environment_id, found, traces)
        if same:
            links |= same
        found = list(
            EvidenceImportCase.no_workspace_objects.filter(links)
            .exclude(id__in=tied | apart)
            .values_list(*_TIE_FIELDS)
        )
    return frozenset(tied)


def _observe_unit(kind: str, source_unit: str) -> str:
    """Effective Observe unit for a case: ERROR_FEED imports store per-case
    ``source_unit`` (session/call/trace) so they tie identically to direct imports."""
    if kind == EvidenceImport.SourceKind.ERROR_FEED:
        if source_unit in (EvidenceImport.SourceKind.SESSION, *_TRACE_KINDS):
            return source_unit
        return EvidenceImport.SourceKind.TRACE
    return kind


def _same_evidence(environment_id, found: list[tuple], traces: SessionTraces) -> Q:
    """The environment's cases with the source or the conversation of a case in
    ``found`` (rows of _TIE_FIELDS), or one of its traces (``traces``); empty when
    none of them names any. A transcript has no source to name, and a blank digest
    says nothing."""
    by_scope: dict[tuple[str, str, UUID], set[str]] = defaultdict(set)
    observe_by_scope: dict[tuple[str, UUID], set[str]] = defaultdict(set)
    digests: set[str] = set()
    for row in found:
        (
            source_id,
            digest,
            kind,
            project_id,
            dataset_id,
            source_run_id,
            source_unit,
        ) = row[3:]
        if digest:
            digests.add(digest)
        if kind == EvidenceImport.SourceKind.TRANSCRIPT:
            continue
        if kind == EvidenceImport.SourceKind.DATASET:
            if dataset_id is not None:
                by_scope[(kind, "evidence_import__dataset_id", dataset_id)].add(
                    source_id
                )
        elif kind == EvidenceImport.SourceKind.FAILING_CASE:
            if source_run_id is not None:
                by_scope[(kind, "source_run_id", source_run_id)].add(source_id)
        elif project_id is not None:
            observe_by_scope[(_observe_unit(kind, source_unit or ""), project_id)].add(
                source_id
            )
    same = Q(content_digest__in=digests) if digests else Q()
    for (kind, field, scope), source_ids in by_scope.items():
        same |= Q(
            evidence_import__source_kind=kind,
            source_id__in=source_ids,
            **{field: scope},
        )
    for (unit, project_id), source_ids in observe_by_scope.items():
        unit_match = Q(evidence_import__source_kind=unit) | Q(
            evidence_import__source_kind=EvidenceImport.SourceKind.ERROR_FEED,
            source_unit=unit,
        )
        if unit == EvidenceImport.SourceKind.TRACE:
            unit_match |= Q(
                evidence_import__source_kind=EvidenceImport.SourceKind.ERROR_FEED,
                source_unit="",
            )
        same |= (
            Q(evidence_import__project_id=project_id, source_id__in=source_ids)
            & unit_match
        )
    same |= traces.tied(found)
    if not same:
        return same
    return same & Q(evidence_import__environment_id=environment_id)


# The Observe kinds read as one trace each; a session is read as every trace in it.
_TRACE_KINDS = (EvidenceImport.SourceKind.CALL, EvidenceImport.SourceKind.TRACE)


class SessionTraces:
    """Request-local session identities and live plus recorded trace pairings.
    Group membership is resolved in batches, separately for each project.
    """

    def __init__(self, environment_id) -> None:
        self.environment_id = environment_id
        self._owners: dict[UUID, dict[str, str]] = {}
        self._aliases: dict[UUID, dict[str, str]] = {}
        # A trace is paired with a survivor once, regardless of alias count.
        self._pairs: dict[UUID, set[tuple[str, str]]] = {}
        # (traces, sessions) covered by each preloaded project entry so a source
        # added concurrently after ``preload`` is still checked.
        self._preloaded: dict[UUID, tuple[frozenset[str], frozenset[str]]] = {}
        self._confirmed = False
        self._recorded: set[UUID] = set()

    def tied(self, found: list[tuple]) -> Q:
        """Match session aliases and their individual calls and traces by project."""
        sessions: dict[UUID, set[str]] = defaultdict(set)
        traces: dict[UUID, set[str]] = defaultdict(set)
        for row in found:
            source_id, kind, project_id, source_unit = row[3], row[5], row[6], row[9]
            if project_id is None:
                continue
            unit = _observe_unit(kind, source_unit or "")
            if unit == EvidenceImport.SourceKind.SESSION:
                sessions[project_id].add(source_id)
            elif unit in _TRACE_KINDS:
                traces[project_id].add(source_id)
        same = Q()
        for project_id in sessions.keys() | traces.keys():
            pairs = self._of(project_id)
            owners = self._owners[project_id]
            selected = {owners[sid] for sid in sessions[project_id] if sid in owners}
            in_sessions = {trace for trace, owner in pairs if owner in selected}
            selected.update(
                owner for trace, owner in pairs if trace in traces[project_id]
            )
            of_traces = {sid for sid, owner in owners.items() if owner in selected}
            if in_sessions:
                same |= Q(
                    evidence_import__project_id=project_id,
                    source_id__in=in_sessions,
                ) & (
                    Q(evidence_import__source_kind__in=_TRACE_KINDS)
                    | Q(
                        evidence_import__source_kind=EvidenceImport.SourceKind.ERROR_FEED,
                        source_unit__in=(*_TRACE_KINDS, ""),
                    )
                )
            if of_traces:
                same |= Q(
                    evidence_import__project_id=project_id,
                    source_id__in=of_traces,
                ) & (
                    Q(evidence_import__source_kind=EvidenceImport.SourceKind.SESSION)
                    | Q(
                        evidence_import__source_kind=EvidenceImport.SourceKind.ERROR_FEED,
                        source_unit=EvidenceImport.SourceKind.SESSION,
                    )
                )
        return same

    def _cases(self, project_id: UUID | None = None):
        cases = EvidenceImportCase.no_workspace_objects.filter(
            evidence_import__environment_id=self.environment_id,
            evidence_import__project_id__isnull=False,
            evidence_import__source_kind__in=(
                EvidenceImport.SourceKind.SESSION,
                *_TRACE_KINDS,
                EvidenceImport.SourceKind.ERROR_FEED,
            ),
        )
        if project_id is not None:
            cases = cases.filter(evidence_import__project_id=project_id)
        return cases.order_by()

    def _sources(self, project_id: UUID | None = None):
        rows = (
            self._cases(project_id)
            .values_list(
                "evidence_import__project_id",
                "evidence_import__source_kind",
                "source_unit",
                "source_id",
            )
            .distinct()
        )
        for pid, kind, unit, source in rows.iterator():
            yield (
                pid,
                _observe_unit(kind, unit) == EvidenceImport.SourceKind.SESSION,
                source,
            )

    def confirm(self) -> None:
        """Under the environment lock, before writing, check the source snapshot.
        A concurrent import may have introduced a new source. Refuse for retry
        instead of calling Observe under the lock or after commit.
        """
        from simulate.services.hosted_harness import HostedHarnessError

        for pid, is_session, source in self._sources():
            covered = self._preloaded.get(pid)
            if not covered or source not in covered[1 if is_session else 0]:
                raise HostedHarnessError(
                    "evidence_sources_unreadable",
                    "Imported sources changed; try again",
                    status_code=503,
                )
        self._confirmed = True

    def preload(
        self,
        *,
        project_id: UUID | None = None,
        sessions: Iterable[str] = (),
        traces: Iterable[str] = (),
    ) -> None:
        """Resolve existing and incoming sources before locking or storing anything."""
        by_project: dict[UUID, set[str]] = defaultdict(set)
        trace_ids: dict[UUID, set[str]] = defaultdict(set)
        for pid, is_session, source in self._sources():
            if is_session:
                by_project[pid].add(source)
            else:
                trace_ids[pid].add(source)
        if project_id is not None:
            by_project[project_id].update(sessions)
            trace_ids[project_id].update(traces)
        for pid in by_project.keys() | trace_ids.keys():
            self._resolve(pid, trace_ids[pid], by_project[pid])
            self._preloaded[pid] = (
                frozenset(trace_ids[pid]),
                frozenset(by_project[pid]),
            )

    def hidden_aliases(
        self, environment: HostedHarnessJob, project_id: UUID, incoming: list[str]
    ) -> set[str]:
        """Skip an alternative id of an already hidden session on restricted creates.
        Re-importing the original id still keeps the existing private case history.
        """
        from simulate.services.harness_verify import preview_required_held_back

        owners = self._owners[project_id]
        if not incoming or len(set(owners.values())) == len(owners):
            return set()
        readable = frozenset(preview_required_held_back(environment).seen_keys)
        hidden = unreadable_case_ids(self.environment_id, readable, traces=self)
        # The response must include pairings captured by this import too.
        self._recorded.discard(project_id)
        sources = EvidenceImportCase.no_workspace_objects.filter(
            Q(evidence_import__source_kind=EvidenceImport.SourceKind.SESSION)
            | Q(
                evidence_import__source_kind=EvidenceImport.SourceKind.ERROR_FEED,
                source_unit="session",
            ),
            id__in=hidden,
            evidence_import__project_id=project_id,
        ).values_list("source_id", flat=True)
        held: dict[str, set[str]] = defaultdict(set)
        for source in sources:
            held[owners[source]].add(source)
        return {
            source
            for source in incoming
            if (group := held.get(owners[source]))
            and (len(group) > 1 or source not in group)
        }

    def _resolve(self, project_id: UUID, traces: set[str], sessions: set[str]) -> None:
        covered = self._preloaded.get(project_id)
        if covered and traces <= covered[0] and sessions <= covered[1]:
            return
        try:
            from tracer.selectors.observe_evidence import session_survivors

            owners, aliases = (
                session_survivors(sorted(sessions)) if sessions else ({}, {})
            )
            self._owners[project_id] = owners
            self._aliases[project_id] = aliases
            self._pairs[project_id] = (
                traces_in_sessions(
                    str(project_id),
                    sorted(traces),
                    {owner: owner for owner in owners.values()},
                )
                if sessions and traces
                else set()
            )
        except Exception as exc:  # noqa: BLE001 - Observe lookup errors map to 503
            from simulate.services.hosted_harness import HostedHarnessError

            logger.exception(
                "evidence_trace_sessions_unreadable",
                environment_id=str(self.environment_id),
                error_type=type(exc).__name__,
            )
            raise HostedHarnessError(
                "evidence_sources_unreadable",
                "Could not read the sessions of the imported traces; try again",
                status_code=503,
            ) from exc

    def _of(self, project_id: UUID) -> set[tuple[str, str]]:
        """Supplement the live pairs with the identities captured at first read."""
        if project_id in self._recorded:
            return self._pairs[project_id]
        if self._confirmed:
            # Only sources present at the locked check belong to this snapshot.
            if project_id not in self._preloaded:
                self._owners[project_id] = {}
                return set()
            trace_ids, _ = self._preloaded[project_id]
        else:
            sessions: set[str] = set()
            traces: set[str] = set()
            for _, is_session, source in self._sources(project_id):
                (sessions if is_session else traces).add(source)
            self._resolve(project_id, traces, sessions)
            trace_ids = frozenset(traces)
        pairs = self._pairs[project_id]
        owners = self._owners[project_id]
        if owners and trace_ids:
            self._add_recorded(project_id, trace_ids, pairs)
        self._recorded.add(project_id)
        return pairs

    def _add_recorded(
        self, project_id: UUID, trace_ids: frozenset[str], pairs: set[tuple[str, str]]
    ) -> None:
        from tracer.selectors.observe_evidence import canonical_observe_id

        # Keep only pairs of imported ids. A session may have many other traces.
        given: dict[str, list[str]] = defaultdict(list)
        for trace in trace_ids:
            given[canonical_observe_id(trace)].append(trace)
        owners = self._owners[project_id]
        aliases = self._aliases[project_id]
        rows = (
            self._cases(project_id)
            .filter(paired_source_ids__isnull=False)
            .values_list(
                "evidence_import__source_kind",
                "source_unit",
                "source_id",
                "paired_source_ids",
            )
        )
        for kind, unit, source, paired in rows.iterator(chunk_size=100):
            if _observe_unit(kind, unit) == EvidenceImport.SourceKind.SESSION:
                if source in owners:
                    pairs.update(
                        (trace, owners[source])
                        for raw in paired
                        for trace in given.get(canonical_observe_id(raw), ())
                    )
            else:
                for session in paired:
                    if owner := aliases.get(canonical_observe_id(session)):
                        pairs.update(
                            (trace, owner)
                            for trace in given.get(canonical_observe_id(source), ())
                        )


def _provenance(
    cases: list[EvidenceImportCase],
) -> tuple[dict[UUID, int], dict[UUID, DuplicateOf]]:
    """What the review says of each case's other sources: how many more sources a
    case has (its duplicates in any import still kept), by case id, and the cases
    already imported elsewhere that a case repeats, to open that import's review,
    by their id."""
    also = dict(
        EvidenceImportCase.no_workspace_objects.filter(
            duplicate_of__in=[case.id for case in cases],
            evidence_import__deleted=False,
        )
        .order_by()
        .values_list("duplicate_of_id")
        .annotate(count=Count("id"))
    )
    repeated = {
        case_id: DuplicateOf(
            import_id=import_id, case_id=case_id, scenario_name=scenario_name
        )
        for case_id, import_id, scenario_name in (
            EvidenceImportCase.no_workspace_objects.filter(
                id__in=[case.duplicate_of_id for case in cases if case.duplicate_of_id]
            ).values_list("id", "evidence_import_id", "scenario_name")
        )
    }
    return also, repeated


def _stored_redaction(evidence_import: EvidenceImport) -> Redaction:
    """What redaction replaced when the transcripts were stored. Their values
    were never kept, so none is listed."""
    stored = StoredRedaction.model_validate(evidence_import.redaction)
    return Redaction(
        method=stored.method, reason=stored.reason, findings=(), total=stored.total
    )


def _within(evidence: SourceEvidence, chars: int) -> SourceEvidence:
    """``evidence`` with at most ``chars`` characters of text redaction must
    read: the conversation, the tool calls' names, inputs, outputs and errors,
    the labels' names, values and notes, and the expected outcome. The parts
    share ``chars`` evenly, a part needing less giving the rest to the others. A
    cut keeps the start and says so."""
    sizes = (
        sum(len(turn.text) for turn in evidence.turns),
        sum(_call_size(call) for call in evidence.tool_calls or ()),
        sum(_label_size(label) for label in evidence.labels),
        len(evidence.expected or ""),
    )
    if sum(sizes) <= chars:
        return evidence
    turns_room, calls_room, labels_room, expected_room = _shares(sizes, chars)
    turns, turns_cut, omitted = _cut_turns(evidence.turns, turns_room)
    calls, calls_cut = _cut_calls(evidence.tool_calls, calls_room)
    labels, labels_cut = _cut_labels(evidence.labels, labels_room)
    expected = evidence.expected
    if expected is not None:
        expected, _ = _clip(expected, expected_room)
    return replace(
        evidence,
        turns=turns,
        turns_truncated=evidence.turns_truncated or turns_cut,
        turns_omitted=evidence.turns_omitted + omitted,
        tool_calls=calls,
        tool_calls_truncated=evidence.tool_calls_truncated or calls_cut,
        labels=labels,
        labels_truncated=evidence.labels_truncated or labels_cut,
        expected=expected,
        expected_truncated=evidence.expected_truncated or expected != evidence.expected,
    )


# Each counts what redaction reads of it (``_texts``), so the budget bounds that.
def _call_size(call: ToolCall) -> int:
    return len(call.name) + len(call.input) + len(call.output) + len(call.error)


def _label_size(label: Label) -> int:
    return len(label.name) + len(_label_text(label.value)) + len(label.notes)


def _shares(sizes: tuple[int, ...], total: int) -> list[int]:
    """``total`` split evenly across parts, none given more than its size."""
    shares = [0] * len(sizes)
    left = total
    for done, index in enumerate(sorted(range(len(sizes)), key=lambda i: sizes[i])):
        shares[index] = min(sizes[index], left // (len(sizes) - done))
        left -= shares[index]
    return shares


def _clip(text: str, room: int) -> tuple[str, int]:
    """``text`` cut to ``room``, never through a value redaction replaces, and
    the room left after it."""
    kept = cut_clear(text, max(0, room))
    return kept, room - len(kept)


def _cut_turns(
    turns: tuple[Turn, ...], room: int
) -> tuple[tuple[Turn, ...], bool, int]:
    """``turns`` in ``room`` characters: the last turns, then the first, and
    how many middle turns were left out. The last turn always stays (cut when
    it alone is too long), since a failure often comes at the end."""
    if sum(len(turn.text) for turn in turns) <= room:
        return turns, False, 0
    tail_room = room // 2
    tail: list[Turn] = []
    end = len(turns)
    while end > 0 and tail_room > 0:
        turn = turns[end - 1]
        if len(turn.text) > tail_room:
            if not tail:
                text, _ = _clip(turn.text, tail_room)
                tail.append(replace(turn, text=text, truncated=True))
                tail_room, end = 0, end - 1
            break
        tail.append(turn)
        tail_room -= len(turn.text)
        end -= 1
    head_room = room - room // 2 + tail_room
    head: list[Turn] = []
    start = 0
    while start < end and head_room > 0:
        turn = turns[start]
        text, head_room = _clip(turn.text, head_room)
        head.append(
            replace(turn, text=text, truncated=turn.truncated or text != turn.text)
        )
        start += 1
    return tuple(head + tail[::-1]), True, end - start


def _cut_calls(
    calls: tuple[ToolCall, ...] | None, room: int
) -> tuple[tuple[ToolCall, ...] | None, bool]:
    """``calls`` in ``room`` characters, failed calls given room first, then
    shown in the order they ran."""
    if calls is None:
        return None, False
    kept: dict[int, ToolCall] = {}
    cut = False
    for index in sorted(range(len(calls)), key=lambda i: (not calls[i].failed, i)):
        call = calls[index]
        if room <= 0:
            cut = True
            break
        name, room = _clip(call.name, room)
        given, room = _clip(call.input, room)
        taken, room = _clip(call.output, room)
        error, room = _clip(call.error, room)
        cut = cut or (name, given, taken, error) != (
            call.name,
            call.input,
            call.output,
            call.error,
        )
        kept[index] = replace(
            call,
            name=name,
            input=given,
            output=taken,
            error=error,
            input_truncated=call.input_truncated or given != call.input,
            output_truncated=call.output_truncated or taken != call.output,
        )
    return tuple(kept[index] for index in sorted(kept)), cut


def _cut_labels(labels: tuple[Label, ...], room: int) -> tuple[tuple[Label, ...], bool]:
    kept: list[Label] = []
    cut = False
    for label in labels:
        if room <= 0 and _label_size(label):
            return tuple(kept), True
        name, room = _clip(label.name, room)
        written = _label_text(label.value)
        shown, room = _clip(written, room)
        # A structured value that does not fit is kept as the start of its JSON.
        value = label.value if shown == written else shown
        notes, room = _clip(label.notes, room)
        cut = cut or (name, value, notes) != (label.name, label.value, label.notes)
        kept.append(replace(label, name=name, value=value, notes=notes))
    return tuple(kept), cut


def _row_name(evidence_import: EvidenceImport, case: EvidenceImportCase) -> str:
    """What a dataset row is called in the review: its dataset, since a row id
    says nothing to a person. Deleting the dataset deletes its imports."""
    dataset = evidence_import.dataset
    return f"Row from {dataset.name}" if dataset else ""


def _case(
    case: EvidenceImportCase,
    evidence: SourceEvidence | None,
    source_kind: str,
    stored: StoredTranscript | None = None,
    *,
    name: str = "",
    also_from: int = 0,
    duplicate_of: DuplicateOf | None = None,
    deferred: bool = False,
    simulated: bool = False,
) -> CaseBundle:
    """One case as the review shows it; ``stored`` is a transcript case's text and
    ``name`` what any other case is called (blank for an Observe source).
    ``also_from`` and ``duplicate_of`` are its other sources (``_provenance``).
    ``deferred`` is True when a read source was skipped to keep the bundle within
    one batch."""
    row = source_kind == EvidenceImport.SourceKind.DATASET
    unread = case.parts is None and stored is None
    if evidence is None:
        if deferred and not unread:
            return CaseBundle(
                id=case.id,
                source_id=case.source_id,
                name=name,
                status=case.status,
                reason=case.reason,
                source_available=True,
                scenario_key=case.scenario_key,
                scenario_name=case.scenario_name,
                new_checks=_new_checks(case),
                changed_since_import=None,
                trace_ids=(),
                started_at=None,
                ended_at=None,
                transcript=TranscriptPart(status="missing", reason=READ_ON_OPEN),
                tool_calls=ToolCallsPart(status="missing", reason=READ_ON_OPEN),
                tool_inputs=EvidencePart(status="missing", reason=READ_ON_OPEN),
                tool_outputs=EvidencePart(status="missing", reason=READ_ON_OPEN),
                starting_state=EvidencePart(status="missing", reason=STATE_MISSING),
                labels=LabelsPart(status="missing", reason=READ_ON_OPEN),
                expected_outcome=ExpectedOutcomePart(
                    status="missing", reason=READ_ON_OPEN
                ),
                also_from=also_from,
                duplicate_of=duplicate_of,
                simulated=simulated,
            )
        # A drafted, blocked or added case keeps what became of it; only one
        # still waiting reads as unavailable. Its evidence is gone either way.
        # One not read yet is read when its batch drafts.
        pending = not unread and case.status == EvidenceImportCase.Status.PENDING
        reason = (
            READ_LATER
            if unread
            else case.reason
            if case.status == EvidenceImportCase.Status.UNAVAILABLE
            else ROW_UNAVAILABLE
            if row
            else SOURCE_UNAVAILABLE
        )
        return CaseBundle(
            id=case.id,
            source_id=case.source_id,
            name=name,
            status=EvidenceImportCase.Status.UNAVAILABLE if pending else case.status,
            reason=reason if pending or not case.reason else case.reason,
            source_available=unread,
            scenario_key=case.scenario_key,
            scenario_name=case.scenario_name,
            new_checks=_new_checks(case),
            changed_since_import=None,
            trace_ids=(),
            started_at=None,
            ended_at=None,
            transcript=TranscriptPart(status="missing", reason=reason),
            tool_calls=ToolCallsPart(status="missing", reason=reason),
            tool_inputs=EvidencePart(status="missing", reason=reason),
            tool_outputs=EvidencePart(status="missing", reason=reason),
            starting_state=EvidencePart(status="missing", reason=STATE_MISSING),
            labels=LabelsPart(status="missing", reason=reason),
            expected_outcome=ExpectedOutcomePart(status="missing", reason=reason),
            also_from=also_from,
            duplicate_of=duplicate_of,
            simulated=simulated,
        )
    digest = evidence_digest(evidence)
    tools = _tools(evidence)
    starting_state = EvidencePart(status="missing", reason=STATE_MISSING)
    labels = _labels(evidence)
    expected = _expected(evidence)
    if stored is not None:
        tools = _tools_as("missing", TRANSCRIPT_NO_TOOLS)
        starting_state = EvidencePart(status="missing", reason=TRANSCRIPT_STATE_MISSING)
        labels = LabelsPart(status="missing", reason=TRANSCRIPT_NO_LABELS)
    elif row:
        tools = _tools_as("missing", ROW_NO_TOOLS)
        starting_state = EvidencePart(status="missing", reason=ROW_STATE_MISSING)
        expected = _expected(evidence, ROW_NO_EXPECTED)
        if not evidence.labels:
            labels = LabelsPart(status="missing", reason=ROW_NO_LABELS)
    return CaseBundle(
        id=case.id,
        source_id=case.source_id,
        name=stored.name if stored else name,
        status=case.status,
        reason=case.reason,
        source_available=True,
        scenario_key=case.scenario_key,
        scenario_name=case.scenario_name,
        new_checks=_new_checks(case),
        # Unknown when either side could not be read in full. A transcript has
        # no source to read again, so it is never known.
        changed_since_import=(
            digest != case.digest if digest and case.digest else None
        ),
        trace_ids=tuple(evidence.trace_ids),
        started_at=evidence.started_at,
        ended_at=evidence.ended_at,
        transcript=_transcript(evidence, stored.left_out if stored else 0),
        tool_calls=tools.tool_calls,
        tool_inputs=tools.tool_inputs,
        tool_outputs=tools.tool_outputs,
        starting_state=starting_state,
        labels=labels,
        expected_outcome=expected,
        also_from=also_from,
        duplicate_of=duplicate_of,
        simulated=simulated,
    )


def _expected(
    evidence: SourceEvidence, unrecorded: str = NO_EXPECTED
) -> ExpectedOutcomePart:
    """The expected outcome part; ``unrecorded`` says why there is none."""
    text = evidence.expected
    if text is None:
        return ExpectedOutcomePart(status="missing", reason=unrecorded)
    if not text:
        return ExpectedOutcomePart(status="missing", reason=ROW_EXPECTED_EMPTY)
    if evidence.expected_truncated:
        return ExpectedOutcomePart(status="truncated", reason=CUT_TO_FIT, text=text)
    return ExpectedOutcomePart(status="present", text=text)


def _new_checks(case: EvidenceImportCase) -> tuple[NewCheck, ...]:
    return tuple(
        NewCheck(name=str(one.get("name") or ""), what=str(one.get("what") or ""))
        for one in case.new_sub_goals or []
    )


def _transcript(evidence: SourceEvidence, left_out: int = 0) -> TranscriptPart:
    """The transcript part; ``left_out`` system or tool messages are named."""
    part = _turns_part(evidence)
    if not left_out:
        return part
    note = (
        f"{left_out} system or tool message{'s' if left_out != 1 else ''} "
        "left out: only what the user and the agent said is kept."
    )
    return replace(part, reason=f"{part.reason} {note}".strip())


def _turns_part(evidence: SourceEvidence) -> TranscriptPart:
    turns = evidence.turns
    if evidence.transcript_unreadable and not turns:
        return TranscriptPart(
            status="unreadable", reason="The recorded transcript could not be read."
        )
    if not turns:
        return TranscriptPart(
            status="missing", reason="No conversation text was recorded."
        )
    if evidence.turns_omitted:
        count = evidence.turns_omitted
        return TranscriptPart(
            status="truncated",
            reason=f"{count} middle turn{'s' if count != 1 else ''} left out to fit; "
            "the first and last are kept.",
            turns=turns,
        )
    if evidence.turns_truncated or any(turn.truncated for turn in turns):
        return TranscriptPart(status="truncated", reason=CUT_TO_FIT, turns=turns)
    return TranscriptPart(status="present", turns=turns)


def _tools(evidence: SourceEvidence) -> ToolParts:
    if evidence.tool_calls is None:
        return _tools_as("unreadable", "The tool calls could not be read.")
    calls = evidence.tool_calls
    if not calls and evidence.tool_calls_truncated:
        return _tools_as("truncated", "More steps were recorded than could be shown.")
    if not calls:
        # Observe cannot tell an agent that called no tool from one whose
        # tools are not traced.
        return _tools_as(
            "missing",
            "No tool calls were recorded, or the agent's tools are not traced.",
        )
    listed = (
        ToolCallsPart(
            status="truncated",
            reason="More tool calls were recorded than are shown.",
            calls=calls,
        )
        if evidence.tool_calls_truncated
        else ToolCallsPart(status="present", calls=calls)
    )
    return ToolParts(
        tool_calls=listed,
        tool_inputs=_values(calls, "input", "inputs"),
        tool_outputs=_values(calls, "output", "outputs"),
    )


def _tools_as(status: str, reason: str) -> ToolParts:
    """Every tool part the same: nothing listed, for the one ``reason``."""
    part = EvidencePart(status=status, reason=reason)
    return ToolParts(
        tool_calls=ToolCallsPart(status=status, reason=reason),
        tool_inputs=part,
        tool_outputs=part,
    )


def _values(calls: tuple[ToolCall, ...], field: str, plural: str) -> EvidencePart:
    recorded = [call for call in calls if getattr(call, field)]
    if not recorded:
        return EvidencePart(
            status="missing", reason=f"The tool calls recorded no {plural}."
        )
    if len(recorded) < len(calls):
        return EvidencePart(
            status="partial", reason=f"Some tool calls recorded no {plural}."
        )
    if any(getattr(call, f"{field}_truncated") for call in calls):
        return EvidencePart(status="truncated", reason=CUT_TO_FIT)
    return EvidencePart(status="present")


def _labels(evidence: SourceEvidence) -> LabelsPart:
    labels = evidence.labels
    if not labels:
        return LabelsPart(status="missing", reason="Nobody labelled this source.")
    if evidence.labels_truncated:
        return LabelsPart(status="truncated", reason=CUT_TO_FIT, labels=labels)
    return LabelsPart(status="present", labels=labels)


def _observe_kind(evidence_import: EvidenceImport) -> SourceKind:
    # The model stores the kind as text; its choices are exactly Observe's kinds.
    return cast(SourceKind, evidence_import.source_kind)


def _import_kind(evidence_import: EvidenceImport) -> ImportKind:
    # The model stores the kind as text; its choices are exactly these.
    return cast(ImportKind, evidence_import.source_kind)


def _source_texts(source: SourceEvidence) -> list[tuple[str, int, str, str]]:
    """Every text a source carries, as (part, index, field, text)."""
    values: list[tuple[str, int, str, str]] = [
        ("transcript", i, "text", t.text) for i, t in enumerate(source.turns)
    ]
    for i, call in enumerate(source.tool_calls or ()):
        values += [
            ("tool_calls", i, field, text)
            for field, text in (
                ("name", call.name),
                ("input", call.input),
                ("output", call.output),
                ("error", call.error),
            )
        ]
    for i, label in enumerate(source.labels):
        values += [
            ("labels", i, "name", label.name),
            ("labels", i, "value", _label_text(label.value)),
            ("labels", i, "notes", label.notes),
        ]
    if source.expected:
        values.append(("expected_outcome", 0, "text", source.expected))
    return values


def _texts(
    cases: list[EvidenceImportCase], evidence: Mapping[str, SourceEvidence | None]
) -> list[tuple[EvidenceImportCase, str, int, str, str]]:
    """Every text the bundle carries, as (case, part, index, field, text)."""
    values: list[tuple[EvidenceImportCase, str, int, str, str]] = []
    for case in cases:
        source = evidence.get(case.source_id)
        if source is None:
            continue
        values += [
            (case, part, index, field, text)
            for part, index, field, text in _source_texts(source)
        ]
    return values


def _label_text(value: object) -> str:
    """A label's value as the document shows it: text as written, anything
    else (a score, a choice list, a structured answer) as its JSON."""
    return value if isinstance(value, str) else json.dumps(value)


def _analysed(
    texts: list[str],
) -> tuple[list[list[PiiFinding]], RedactionMethod, str]:
    """Each text's findings, analysed in one batch, with the method and its
    reason. Without Presidio, a fixed-shape match stands in."""
    found = find_pii(texts)
    if found is None:
        return find_pii_basic(texts), "basic", BASIC_REDACTION
    return found, "presidio", ""


def _analysed_sources(
    cases: list[EvidenceImportCase], evidence: Mapping[str, SourceEvidence | None]
) -> tuple[
    dict[tuple[str, str, int, str], tuple[str, list[PiiFinding]]],
    RedactionMethod,
    str,
]:
    """Each unique source's texts analysed once, keyed by
    (source_id, part, index, field). Variants share a ``source_id``, so
    deduplicating keeps redaction within one pass per unique source."""
    unique: list[tuple[str, str, int, str, str]] = []
    seen: set[str] = set()
    for case in cases:
        if case.source_id in seen:
            continue
        source = evidence.get(case.source_id)
        if source is None:
            continue
        seen.add(case.source_id)
        unique += [
            (case.source_id, part, index, field, text)
            for part, index, field, text in _source_texts(source)
        ]
    found, method, reason = _analysed([text for *_, text in unique])
    by_slot = {
        (source_id, part, index, field): (text, hits)
        for (source_id, part, index, field, text), hits in zip(
            unique, found, strict=True
        )
    }
    return by_slot, method, reason


def _redaction_from_analysis(
    cases: list[EvidenceImportCase],
    evidence: dict[str, SourceEvidence | None],
    by_slot: Mapping[tuple[str, str, int, str], tuple[str, list[PiiFinding]]],
    method: RedactionMethod,
    reason: str,
) -> Redaction:
    """Build a ``Redaction`` summary from pre-computed ``_analysed_sources`` results."""
    findings = [
        RedactionFinding(
            case_id=case.id,
            part=part,
            index=index,
            field=field,
            entity=finding.entity,
            start=finding.start,
            end=finding.end,
            value=finding.value,
            replacement=finding.replacement,
        )
        for case, part, index, field, _ in _texts(cases, evidence)
        for finding in by_slot[(case.source_id, part, index, field)][1]
    ]
    return Redaction(
        method=method,
        reason=reason,
        findings=tuple(findings[:MAX_FINDINGS]),
        total=len(findings),
    )


def _redaction(
    cases: list[EvidenceImportCase], evidence: dict[str, SourceEvidence | None]
) -> Redaction:
    """What redaction would replace in every text the bundle carries."""
    by_slot, method, reason = _analysed_sources(cases, evidence)
    return _redaction_from_analysis(cases, evidence, by_slot, method, reason)


def _redact_slot(
    by_slot: Mapping[tuple[str, str, int, str], tuple[str, list[PiiFinding]]],
    source_id: str,
    part: str,
    index: int,
    field: str,
    fallback: str,
) -> str:
    entry = by_slot.get((source_id, part, index, field))
    if entry is None:
        return fallback
    text, hits = entry
    return redact(text, hits) if hits else text


def _redact_label_value(
    value: Any,
    by_slot: Mapping[tuple[str, str, int, str], tuple[str, list[PiiFinding]]],
    source_id: str,
    index: int,
) -> Any:
    entry = by_slot.get((source_id, "labels", index, "value"))
    if entry is None:
        return value
    text, hits = entry
    if not hits:
        return value
    redacted = redact(text, hits)
    if isinstance(value, str):
        return redacted
    try:
        return json.loads(redacted)
    except ValueError:
        return redacted


def _redact_case_bundle(
    bundle: CaseBundle,
    source_id: str,
    by_slot: Mapping[tuple[str, str, int, str], tuple[str, list[PiiFinding]]],
) -> CaseBundle:
    """Return ``bundle`` with turns, tool calls, labels, and expected outcome redacted."""
    turns = tuple(
        replace(
            turn,
            text=_redact_slot(by_slot, source_id, "transcript", i, "text", turn.text),
        )
        for i, turn in enumerate(bundle.transcript.turns)
    )
    calls = tuple(
        replace(
            call,
            name=_redact_slot(by_slot, source_id, "tool_calls", i, "name", call.name),
            input=_redact_slot(
                by_slot, source_id, "tool_calls", i, "input", call.input
            ),
            output=_redact_slot(
                by_slot, source_id, "tool_calls", i, "output", call.output
            ),
            error=_redact_slot(
                by_slot, source_id, "tool_calls", i, "error", call.error
            ),
        )
        for i, call in enumerate(bundle.tool_calls.calls)
    )
    labels = tuple(
        replace(
            label,
            name=_redact_slot(by_slot, source_id, "labels", i, "name", label.name),
            value=_redact_label_value(label.value, by_slot, source_id, i),
            notes=_redact_slot(by_slot, source_id, "labels", i, "notes", label.notes),
        )
        for i, label in enumerate(bundle.labels.labels)
    )
    expected_text = bundle.expected_outcome.text
    if expected_text:
        expected_text = _redact_slot(
            by_slot, source_id, "expected_outcome", 0, "text", expected_text
        )
    return replace(
        bundle,
        transcript=replace(bundle.transcript, turns=turns),
        tool_calls=replace(bundle.tool_calls, calls=calls),
        labels=replace(bundle.labels, labels=labels),
        expected_outcome=replace(bundle.expected_outcome, text=expected_text),
    )


def evidence_document(
    evidence_import: EvidenceImport,
    case_ids: list,
    evidence: dict[str, SourceEvidence] | None = None,
) -> str:
    """The evidence a builder turn reads for ``case_ids``, every value redacted
    (all findings, not only the listed ones), one value per line and no line
    longer than DOCUMENT_LINE_CHARS, since a builder's Read cuts long lines.
    A case with nothing to read is left out."""
    wanted = {str(case_id) for case_id in case_ids}
    cases = [
        case
        for case in evidence_import.cases.all()
        if str(case.id) in wanted
        and case.status != EvidenceImportCase.Status.UNAVAILABLE
    ]
    if evidence is None:
        evidence = current_evidence(evidence_import, cases)
    if is_transcript(evidence_import):
        # Redacted when it was stored.
        reason = StoredRedaction.model_validate(evidence_import.redaction).reason
        redacted = {
            (source_id, part, index, field): text
            for source_id, source in evidence.items()
            for part, index, field, text in _source_texts(source)
        }
    else:
        by_slot, _method, reason = _analysed_sources(cases, evidence)
        redacted = {slot: redact(text, hits) for slot, (text, hits) in by_slot.items()}
    present_cases = [
        (case, src)
        for case in cases
        if (src := evidence.get(case.source_id)) is not None
    ]
    sim_by_source = {
        case.source_id: is_call_simulated(evidence_import, src)
        for case, src in present_cases
    }
    has_simulated = any(sim_by_source.values())
    has_production = any(not flag for flag in sim_by_source.values())
    per_call_tags = (
        evidence_import.source_kind == EvidenceImport.SourceKind.CALL
        and not is_simulated(evidence_import)
        and has_simulated
    )
    lines = _document_head(
        evidence_import,
        reason,
        has_simulated=has_simulated,
        has_production=has_production,
    )
    for case, source in present_cases:
        lines += [
            "",
            _document_case(
                evidence_import,
                case,
                source,
                simulated=(
                    sim_by_source.get(case.source_id) if per_call_tags else None
                ),
            ),
            f"-- transcript: {_transcript(source).status}",
        ]
        for i, turn in enumerate(source.turns):
            lines += _wrapped(
                f"[turn {i + 1}] {turn.role}",
                redacted[(case.source_id, "transcript", i, "text")],
            )
        lines.append(f"-- tool calls: {_tools(source).tool_calls.status}")
        for i, call in enumerate(source.tool_calls or ()):
            call_name = redacted[(case.source_id, "tool_calls", i, "name")]
            lines.append(
                f"[call {i + 1}] {call_name} at {call.at.isoformat()}"
                + (" FAILED" if call.failed else "")
            )
            for field in ("input", "output", "error"):
                text = redacted[(case.source_id, "tool_calls", i, field)]
                if text:
                    lines += _wrapped(f"[call {i + 1}] {field}", text)
        lines.append(f"-- labels: {_labels(source).status}")
        for i, label in enumerate(source.labels):
            name = redacted[(case.source_id, "labels", i, "name")]
            lines += _wrapped(
                f"[label {i + 1}] {name} on the {label.target}",
                redacted[(case.source_id, "labels", i, "value")],
            )
            notes = redacted[(case.source_id, "labels", i, "notes")]
            if notes:
                lines += _wrapped(f"[label {i + 1}] notes", notes)
        if is_dataset(evidence_import):
            lines.append(f"-- expected outcome: {_expected(source).status}")
            if source.expected:
                lines += _wrapped(
                    "[expected outcome]",
                    redacted[(case.source_id, "expected_outcome", 0, "text")],
                )
        elif is_failing_case(evidence_import):
            lines.append(f"-- failure: {_expected(source).status}")
            if source.expected:
                lines += _wrapped(
                    "[failure]",
                    redacted[(case.source_id, "expected_outcome", 0, "text")],
                )
    return "\n".join(lines) + "\n"


def _document_head(
    evidence_import: EvidenceImport,
    reason: str,
    *,
    has_simulated: bool = False,
    has_production: bool = False,
) -> list[str]:
    """What the evidence document says before its cases: where the evidence
    comes from, whether it is production, and what redaction did."""
    redaction = "# Personal data is replaced with tokens such as <EMAIL_ADDRESS>." + (
        f" {reason}" if reason else ""
    )
    if is_transcript(evidence_import):
        return [
            f"# Evidence import {evidence_import.id}: transcripts a person added. "
            "They are not recordings Observe made: never cite a trace or a call.",
            (
                "# The person says they come from production: each case is "
                "regression evidence."
                if is_production(evidence_import)
                else "# The person did not say they come from production. Never "
                "write a case as something a customer did."
            ),
            redaction,
            "# A transcript records no starting state, tool calls or labels: "
            "anything you assume about the starting state is synthetic and must "
            "be labelled so.",
        ]
    if is_dataset(evidence_import):
        return [
            f"# Evidence import {evidence_import.id}: rows a person picked from "
            f"dataset {evidence_import.dataset_id}. They are not recordings "
            "Observe made: never cite a trace or a call.",
            (
                "# The person says they come from production: each case is "
                "regression evidence."
                if is_production(evidence_import)
                else "# The person did not say they come from production. Never "
                "write a case as something a customer did."
            ),
            redaction,
            "# A dataset row records no starting state or tool calls: anything you "
            "assume about the starting state is synthetic and must be labelled so.",
            "# Labels are the row's label columns: input evidence. The expected "
            "outcome is the row's expected outcome column.",
            "# Labels named Account, Persona or Record are the row's starting "
            "facts: seed them as the scenario's records and caller, as written.",
        ]
    if is_failing_case(evidence_import):
        return [
            f"# Evidence import {evidence_import.id}: failing simulation cases "
            "from an earlier run of this environment.",
            "# These are simulated failures, not production recordings. Write "
            "variations that preserve the parent scenario's checks and test the "
            "same failure mode under different personas, wording, and data values.",
            redaction,
        ]
    if is_error_feed(evidence_import):
        return [
            f"# Evidence import {evidence_import.id}: production failure traces "
            f"from Error Feed issues in Observe project {evidence_import.project_id}.",
            "# These are production failures: each case becomes a regression scenario "
            "that reproduces the failure mode cleanly.",
            redaction,
            "# Observe never records the starting state: anything you assume about "
            "it is synthetic and must be labelled so.",
            "# Labels are what annotators said: input evidence, not the expected answer.",
        ]
    kind = evidence_import.source_kind
    all_simulated = is_simulated(evidence_import) or (
        kind == EvidenceImport.SourceKind.CALL and has_simulated and not has_production
    )
    mixed_calls = (
        kind == EvidenceImport.SourceKind.CALL
        and not is_simulated(evidence_import)
        and has_simulated
        and has_production
    )
    if is_simulated(evidence_import):
        provenance_line = (
            f"# These {kind}s come from a Simulator project: simulated, not "
            "production. Never write a case as something a customer did."
        )
    elif all_simulated:
        provenance_line = (
            f"# These {kind}s are simulated runs, not production. Never write "
            "a case as something a customer did."
        )
    elif mixed_calls:
        provenance_line = (
            f"# Some of these {kind}s are simulated and some are production: "
            "each case says which. Never write a simulated case as something "
            "a customer did."
        )
    else:
        provenance_line = (
            f"# These are production {kind}s: each case is regression evidence."
        )
    return [
        f"# Evidence import {evidence_import.id}: {kind}s "
        f"from Observe project {evidence_import.project_id}.",
        provenance_line,
        redaction,
        "# Observe never records the starting state: anything you assume about "
        "it is synthetic and must be labelled so.",
        "# Labels are what annotators said: input evidence, not the expected answer.",
    ]


def _document_case(
    evidence_import: EvidenceImport,
    case: EvidenceImportCase,
    source: SourceEvidence,
    *,
    simulated: bool | None = None,
) -> str:
    if is_failing_case(evidence_import):
        return (
            f"== case {case.id} (failing case {case.source_scenario_key}, "
            f"variation {case.variant or 1}, run {case.source_run_id})"
        )
    if is_error_feed(evidence_import):
        issue_tag = f", issue {case.source_ref}" if case.source_ref else ""
        unit = case.source_unit or "trace"
        if source.started_at is None or source.ended_at is None:
            return f"== case {case.id} ({unit} {case.source_id}{issue_tag})"
        return (
            f"== case {case.id} ({unit} {case.source_id}{issue_tag}, "
            f"traces {', '.join(source.trace_ids)}, "
            f"{source.started_at.isoformat()} to {source.ended_at.isoformat()})"
        )
    origin_tag = ""
    if simulated is not None:
        origin_tag = ", simulated" if simulated else ", production"
    if source.started_at is None or source.ended_at is None:
        noun = source_noun(evidence_import.source_kind)
        return f"== case {case.id} ({noun} {case.source_id}{origin_tag})"
    return (
        f"== case {case.id} ({evidence_import.source_kind} {case.source_id}{origin_tag}, "
        f"traces {', '.join(source.trace_ids)}, "
        f"{source.started_at.isoformat()} to {source.ended_at.isoformat()})"
    )


def _wrapped(head: str, text: str) -> list[str]:
    """``head: text`` as lines of at most DOCUMENT_LINE_CHARS, newlines kept
    as separate lines, each continuation marked."""
    room = DOCUMENT_LINE_CHARS - len(head) - len(" (cont.): ")
    pieces = [
        line[start : start + room]
        for line in (text.splitlines() or [""])
        for start in range(0, max(len(line), 1), room)
    ]
    return [
        f"{head}{' (cont.)' if n else ''}: {piece}" for n, piece in enumerate(pieces)
    ]
