"""Making an evidence import: the Observe sessions or calls or the dataset rows
a person picked, or transcripts they added, frozen for one environment so a
test can be drafted from them.

Nothing here drafts a scenario or starts a run.
"""

from __future__ import annotations

import copy
import hashlib
import json
from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

import structlog
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from model_hub.models.develop_dataset import Dataset
from simulate.models import (
    EvidenceImport,
    EvidenceImportCase,
    HarnessScenarioLabel,
    HarnessSuiteMember,
    HostedHarnessJob,
    TestExecution,
)
from simulate.pydantic_schemas.evidence_import import FACT_ROLES, DatasetColumns
from simulate.selectors.dataset_evidence import (
    MEDIA_TYPES,
    dataset_columns,
    dataset_row_ids,
)
from simulate.selectors.evidence_import import (
    DRAFT_BATCH,
    MAX_IMPORT_SOURCES,
    OPEN_CASE_STATUSES,
    RETRIED_LATER,
    ROW_NOT_FOUND,
    SOURCE_NOT_FOUND,
    VARIANTS,
    content_digest,
    current_evidence,
    evidence_digest,
    evidence_parts,
    import_evidence,
    import_rows,
    redacted_texts,
    stored_transcripts,
    transcript_evidence,
)
from simulate.services.evidence_drafts import CATALOGUE, stop_drafting
from simulate.services.harness_versioning import archives, drafts
from simulate.services.harness_versioning.versions import suite_documents
from simulate.services.hosted_harness import DELETE_CANCEL_REASON, HostedHarnessError
from simulate.utils.transcript_parse import (
    Format,
    ParsedTranscript,
    TranscriptError,
    parse_transcript,
)
from tracer.models.project import Project
from tracer.selectors.observe_evidence import SourceEvidence, SourceKind

logger = structlog.get_logger(__name__)

# The environment's record of recent adds, keyed by request key, beside Save's own.
EVIDENCE_ADDS = "evidence_adds"
# Save refusals a later Save from the unsaved changes could not clear either: the whole add is refused and rolled back,
# so no open draft is left to block Fix my agent and the cases can be added again.
_REFUSE_WHOLE_ADD = frozenset({"draft_not_runnable"})


@dataclass(frozen=True)
class ImportSettings:
    """What the person asked of the import's drafts, and where they go."""

    goal: str = EvidenceImport.Goal.REPRODUCE
    starting_data: str = EvidenceImport.StartingData.SYNTHETIC
    suite: str = ""
    tags: list[str] = field(default_factory=list)

    def fields(self) -> dict[str, Any]:
        return {
            "goal": self.goal,
            "starting_data": self.starting_data,
            "suite": self.suite,
            "tags": list(self.tags),
        }


# Default reproduce trials per source kind (0 = no automatic private reproduce run).
ERROR_FEED_REPRODUCE_TRIALS = 3
FAILING_CASE_REPRODUCE_TRIALS = 1
FAILING_CASE_VARIATIONS = 3


def require_production_scenarios_allowed(
    environment: HostedHarnessJob,
    *,
    source_kind: str,
    project: Project | None = None,
    declared_production: bool = False,
) -> None:
    """Enforce the workspace's ``allow_production_scenarios`` setting (E9–E11).

    Refuses production Observe, Error Feed, or declared-production dataset/transcript
    imports with 403 ``production_scenarios_disabled`` when turned off by an admin.
    Failing cases, Simulator projects, and non-production datasets/transcripts remain
    allowed.
    """
    workspace = environment.workspace
    if workspace is None or workspace.allow_production_scenarios:
        return
    is_prod_source = (
        source_kind
        in (
            EvidenceImport.SourceKind.SESSION,
            EvidenceImport.SourceKind.CALL,
            EvidenceImport.SourceKind.TRACE,
            EvidenceImport.SourceKind.ERROR_FEED,
        )
        and (project is None or project.simulation_agent_id is None)
    ) or (
        source_kind
        in (
            EvidenceImport.SourceKind.TRANSCRIPT,
            EvidenceImport.SourceKind.DATASET,
        )
        and declared_production
    )
    if is_prod_source:
        raise HostedHarnessError(
            "production_scenarios_disabled",
            "Scenarios from production are turned off in this workspace. Ask a "
            "workspace admin to enable it in Environment settings, or add scenarios "
            "from failing cases, a dataset, or a synthetic transcript.",
            status_code=403,
        )


def require_import_production_scenarios_allowed(
    evidence_import: EvidenceImport,
    *,
    environment: HostedHarnessJob | None = None,
) -> None:
    """Enforce ``allow_production_scenarios`` for an existing ``EvidenceImport``."""
    require_production_scenarios_allowed(
        environment or evidence_import.environment,
        source_kind=evidence_import.source_kind,
        project=evidence_import.project,
        declared_production=evidence_import.declared_production,
    )


@dataclass(frozen=True)
class ErrorFeedPick:
    """One situation or trace selected from an Error Feed issue."""

    cluster_id: str
    source_id: str
    unit: SourceKind = "trace"


def too_many(source_kind: str) -> HostedHarnessError:
    """The refusal of a pick larger than an import takes, in the words the
    import dialog uses for what was picked."""
    if source_kind == EvidenceImport.SourceKind.DATASET:
        message = f"An import takes up to {MAX_IMPORT_SOURCES:,} rows. Pick fewer."
    else:
        message = (
            f"An import takes up to {MAX_IMPORT_SOURCES:,} {source_kind}s. Pick "
            "fewer, or narrow the filter."
        )
    return HostedHarnessError("evidence_import_too_large", message, status_code=400)


def create_evidence_import(
    *,
    environment: HostedHarnessJob,
    project: Project,
    source_kind: SourceKind,
    source_ids: list[str],
    user,
    source_issue=None,
    evidence: dict[str, SourceEvidence] | None = None,
    settings: ImportSettings | None = None,
    selection: dict | None = None,
    repeat_reads: RepeatReads | None = None,
) -> tuple[EvidenceImport, dict[str, SourceEvidence]]:
    """Freeze ``source_ids`` as an import for ``environment``. The first batch is
    read now, each source with a fingerprint of what it holds (blank when part of
    it could not be read); the rest are read when their batch drafts.
    ``source_issue`` is the Error Feed issue they are traces of, when an epoch is
    run from it. Returns the import and the evidence it was made from, so the
    caller can show it without reading Observe again.

    ``repeat_reads`` is what the sources of the cases this import may repeat hold
    now (``read_repeat_candidates``). A caller that already holds the environment's
    lock reads them before taking it and passes them in; otherwise they are read
    here, before the lock."""
    first = source_ids[:DRAFT_BATCH]
    require_production_scenarios_allowed(
        environment, source_kind=source_kind, project=project
    )
    if evidence is None:
        evidence = import_evidence(project, source_kind, first)
    if repeat_reads is None:
        repeat_reads = read_repeat_candidates(
            environment.id,
            keys=[(source_kind, project.id, one) for one in source_ids],
            evidence=evidence,
        )
    with transaction.atomic():
        environment = lock_import_environment(environment.id)
        evidence_import = EvidenceImport.objects.create(
            organization_id=environment.organization_id,
            workspace_id=environment.workspace_id,
            environment=environment,
            project=project,
            source_issue=source_issue,
            agent_version_id=environment.agent_version_id,
            source_kind=source_kind,
            selection=selection,
            created_by=user,
            **(settings or ImportSettings()).fields(),
        )
        _store_cases(
            evidence_import,
            [
                _case(evidence_import, position, source_id, evidence.get(source_id))
                if position < DRAFT_BATCH
                else _unread(evidence_import, position, source_id)
                for position, source_id in enumerate(source_ids)
            ],
            reads=repeat_reads,
        )
        _add_variants(evidence_import)
    return evidence_import, evidence


def create_error_feed_import(
    *,
    environment: HostedHarnessJob,
    project: Project,
    picks: list[ErrorFeedPick],
    user,
    reproduce: bool = True,
    settings: ImportSettings | None = None,
) -> tuple[EvidenceImport, dict[str, SourceEvidence]]:
    """Freeze situations/traces picked from Error Feed issues on ``project``.
    Stores per-case ``source_issue`` and ``source_unit`` so one import can span
    multiple issues and mixed session/call/trace units without colliding with
    ``AgentFixIssueJob`` (which owns ``EvidenceImport.source_issue``)."""
    from simulate.selectors.agent_fix_issue import requested_issue

    require_production_scenarios_allowed(
        environment,
        source_kind=EvidenceImport.SourceKind.ERROR_FEED,
        project=project,
    )
    if not picks:
        raise HostedHarnessError(
            "evidence_selection_empty",
            "Pick at least one Error Feed issue or situation.",
            status_code=400,
        )
    if len(picks) > MAX_IMPORT_SOURCES:
        raise too_many("trace")

    # Resolve live TraceErrorGroup per distinct cluster_id in one pass.
    issues_by_cid = {}
    for cid in dict.fromkeys(p.cluster_id for p in picks):
        issue = requested_issue(cid, project)
        if issue is None:
            raise HostedHarnessError(
                "issue_not_found",
                f"Error Feed issue {cid} was not found in this project.",
                status_code=404,
            )
        issues_by_cid[cid] = issue

    # Deduplicate by source_id while keeping pick order.
    unique_picks: list[ErrorFeedPick] = []
    seen_ids: set[str] = set()
    for pick in picks:
        if pick.source_id not in seen_ids:
            seen_ids.add(pick.source_id)
            unique_picks.append(pick)

    first = unique_picks[:DRAFT_BATCH]
    by_unit: dict[SourceKind, list[str]] = defaultdict(list)
    for pick in first:
        by_unit[pick.unit].append(pick.source_id)
    evidence: dict[str, SourceEvidence] = {}
    shared_by = max(1, min(len(unique_picks), DRAFT_BATCH))
    for unit, unit_ids in by_unit.items():
        evidence.update(import_evidence(project, unit, unit_ids, shared_by=shared_by))

    fields = (settings or ImportSettings()).fields()
    fields["goal"] = EvidenceImport.Goal.REPRODUCE
    repeat_reads = read_repeat_candidates(
        environment.id,
        keys=[
            (_feed_unit(pick.unit), project.id, pick.source_id) for pick in unique_picks
        ],
        evidence=evidence,
    )
    with transaction.atomic():
        environment = lock_import_environment(environment.id)
        evidence_import = EvidenceImport.objects.create(
            organization_id=environment.organization_id,
            workspace_id=environment.workspace_id,
            environment=environment,
            project=project,
            source_issue=None,
            agent_version_id=environment.agent_version_id,
            source_kind=EvidenceImport.SourceKind.ERROR_FEED,
            reproduce_trials=ERROR_FEED_REPRODUCE_TRIALS if reproduce else 0,
            created_by=user,
            **fields,
        )
        cases: list[EvidenceImportCase] = []
        for position, pick in enumerate(unique_picks):
            issue = issues_by_cid[pick.cluster_id]
            if position < DRAFT_BATCH:
                case = _case(
                    evidence_import,
                    position,
                    pick.source_id,
                    evidence.get(pick.source_id),
                )
            else:
                case = _unread(evidence_import, position, pick.source_id)
            case.source_unit = pick.unit
            case.source_issue_id = issue.id
            case.source_ref = issue.cluster_id[:SOURCE_REF_CHARS]
            cases.append(case)
        _store_cases(evidence_import, cases, reads=repeat_reads)
    return evidence_import, evidence


def cases_not_failing(keys: list[str]) -> HostedHarnessError:
    """The refusal of ``keys`` that name no failing or flaky case of the run."""
    sample = ", ".join(keys[:5])
    more = f" (+{len(keys) - 5} more)" if len(keys) > 5 else ""
    return HostedHarnessError(
        "evidence_cases_not_failing",
        f"Only failing or flaky cases from that run can be imported: {sample}{more}.",
        status_code=400,
        details={"invalid_scenario_keys": keys},
    )


def create_failing_case_import(
    *,
    environment: HostedHarnessJob,
    run: TestExecution,
    scenario_keys: list[str],
    user,
    variations_per_case: int = FAILING_CASE_VARIATIONS,
    reproduce: bool = True,
    settings: ImportSettings | None = None,
) -> tuple[EvidenceImport, dict[str, SourceEvidence]]:
    """Freeze failing/flaky cases from one completed run of ``environment`` to
    draft ``variations_per_case`` variations per picked case, followed by an
    optional 1-trial private reproduce check per variation."""
    from simulate.selectors.failing_case_evidence import (
        failing_case_evidence,
        failing_case_source_id,
    )
    from simulate.selectors.runs import user_environment_runs

    if (
        not user_environment_runs(environment)
        .filter(
            test_execution=run,
            state=HostedHarnessJob.State.COMPLETED,
            deleted=False,
        )
        .exists()
    ):
        raise HostedHarnessError(
            "run_not_in_environment",
            "That run does not belong to this environment.",
            status_code=404,
        )
    keys = list(dict.fromkeys(k.strip() for k in scenario_keys if k and k.strip()))
    if not keys:
        raise HostedHarnessError(
            "evidence_selection_empty",
            "Pick at least one failing or flaky case.",
            status_code=400,
        )
    count = max(1, min(5, int(variations_per_case)))
    if len(keys) * count > MAX_IMPORT_SOURCES:
        raise too_many("failing case")

    # Read failing-case transcripts and failure summaries BEFORE acquiring
    # the environment write lock inside the transaction.
    probe_cases = [
        EvidenceImportCase(
            source_id=failing_case_source_id(run.id, key),
            source_run_id=run.id,
            source_scenario_key=key,
        )
        for key in keys
    ]
    evidence = failing_case_evidence(probe_cases, failing_only=True)
    non_failing = [
        key for key in keys if failing_case_source_id(run.id, key) not in evidence
    ]
    if non_failing:
        raise cases_not_failing(non_failing)

    fields = (settings or ImportSettings()).fields()
    fields["goal"] = EvidenceImport.Goal.VARIANTS
    with transaction.atomic():
        environment = lock_import_environment(environment.id)
        evidence_import = EvidenceImport.objects.create(
            organization_id=environment.organization_id,
            workspace_id=environment.workspace_id,
            environment=environment,
            agent_version_id=environment.agent_version_id,
            source_kind=EvidenceImport.SourceKind.FAILING_CASE,
            declared_production=False,
            reproduce_trials=FAILING_CASE_REPRODUCE_TRIALS if reproduce else 0,
            created_by=user,
            **fields,
        )
        cases: list[EvidenceImportCase] = []
        for position, key in enumerate(keys):
            sid = failing_case_source_id(run.id, key)
            for variant_num in range(1, count + 1):
                case = EvidenceImportCase(
                    evidence_import=evidence_import,
                    position=position,
                    source_id=sid,
                    source_ref=key[:SOURCE_REF_CHARS],
                    source_run_id=run.id,
                    source_scenario_key=key,
                    variant=variant_num,
                )
                read_into(
                    evidence_import,
                    case,
                    evidence.get(case.source_id),
                    missing="Failing case transcript could not be read from the run.",
                )
                cases.append(case)
        EvidenceImportCase.objects.bulk_create(cases)
    return evidence_import, evidence


def _add_variants(evidence_import: EvidenceImport) -> None:
    """For a ``variants`` import, the generated variants of each source it can
    read: cases of their own, drafted from the same source, never matched as
    repeats of it or of each other."""
    if evidence_import.goal != EvidenceImport.Goal.VARIANTS:
        return
    sources = EvidenceImportCase.objects.filter(
        evidence_import=evidence_import, variant=0
    ).exclude(status=EvidenceImportCase.Status.UNAVAILABLE)
    EvidenceImportCase.objects.bulk_create(
        EvidenceImportCase(
            evidence_import=evidence_import,
            position=source.position,
            source_id=source.source_id,
            source_ref=source.source_ref,
            variant=variant,
            variant_of=source,
            transcript=source.transcript,
        )
        for source in sources
        for variant in VARIANTS
    )


def read_batch(
    evidence_import: EvidenceImport,
    cases: list[EvidenceImportCase],
    evidence: dict[str, SourceEvidence],
    *,
    reads: RepeatReads | None = None,
) -> None:
    """Record what a batch's sources not read yet hold (``evidence``, read just
    before), and mark each conversation the environment already holds a
    duplicate, so it is not drafted again: the content match a source-key match
    at import could not make. Under the environment's lock, as storing cases is;
    ``reads`` is what the sources of the cases it may repeat held before the lock
    (``read_repeat_candidates``), so none is read under it. A caller that holds
    the lock must pass them, empty when nothing was read ahead: a case with no
    read is then taken as unchanged. Without ``reads`` each is read here, which
    only a caller that holds no lock may do."""
    unread = [case for case in cases if case.parts is None]
    if not unread:
        return
    missing = (
        ROW_NOT_FOUND
        if evidence_import.source_kind == EvidenceImport.SourceKind.DATASET
        else SOURCE_NOT_FOUND
    )
    for case in unread:
        read_into(evidence_import, case, evidence.get(case.source_id), missing=missing)
    sources = [
        case
        for case in unread
        if case.variant == 0
        and case.content_digest
        and case.status != EvidenceImportCase.Status.UNAVAILABLE
    ]
    held = _held(
        evidence_import,
        sources,
        _REPEATED_STATUSES,
        leaving=[c.id for c in cases],
        reads=reads,
    ).by_digest
    for case in sources:
        if originals := held.get(case.content_digest):
            case.status = EvidenceImportCase.Status.DUPLICATE
            case.duplicate_of_id = originals[0].id
        else:
            held[case.content_digest] = [case]
    EvidenceImportCase.objects.bulk_update(
        unread,
        [
            "status",
            "reason",
            "digest",
            "content_digest",
            "parts",
            "duplicate_of",
            "updated_at",
        ],
    )


def _unread(
    evidence_import: EvidenceImport, position: int, source_id: str
) -> EvidenceImportCase:
    """A case whose source is read when its batch drafts."""
    return EvidenceImportCase(
        evidence_import=evidence_import, position=position, source_id=source_id
    )


def selected_sources(
    project: Project,
    source_kind: SourceKind,
    selection: dict,
    *,
    user,
    workspace=None,
) -> list[str]:
    """The ids an Observe select-all picks: what the grid's filter matches in
    ``project`` now, minus the rows unticked, in the grid's order. More than an
    import takes refuses it."""
    from model_hub.services.bulk_selection import (
        resolve_filtered_session_ids,
        resolve_filtered_trace_ids,
    )

    common = {
        "project_id": project.id,
        "filters": selection.get("filter") or [],
        "exclude_ids": selection.get("exclude_ids") or [],
        "organization": project.organization,
        "workspace": workspace,
        "cap": MAX_IMPORT_SOURCES,
        "user": user,
    }
    if source_kind == "session":
        found = resolve_filtered_session_ids(**common)
    else:
        # A call is its trace: the id space of call cases.
        found = resolve_filtered_trace_ids(
            **common,
            is_voice_call=source_kind == "call",
            remove_simulation_calls=bool(selection.get("remove_simulation_calls")),
        )
    if found.truncated:
        raise too_many(source_kind)
    if not found.ids:
        raise HostedHarnessError(
            "evidence_selection_empty",
            "Nothing matches this filter now; widen it and pick again.",
            status_code=400,
        )
    return [str(one) for one in found.ids]


def create_dataset_import(
    *,
    environment: HostedHarnessJob,
    dataset: Dataset,
    columns: DatasetColumns,
    row_ids: list[str],
    production: bool,
    user,
    all_rows: bool = False,
    settings: ImportSettings | None = None,
) -> tuple[EvidenceImport, dict[str, SourceEvidence]]:
    """Freeze ``row_ids`` of ``dataset`` (with ``all_rows``, every row but them)
    as an import for ``environment``, read through ``columns``, the first batch
    with a fingerprint of what it holds now, as an Observe import's sources are.
    Nothing of the rows is stored: they are read again on every view.
    ``production`` is what the person said about where they come from. A column
    that is not the dataset's, or holds media, refuses the import. Each row is a request, not a
    recording, so a dataset import drafts no variants."""
    _check_columns(dataset, columns)
    require_production_scenarios_allowed(
        environment,
        source_kind=EvidenceImport.SourceKind.DATASET,
        declared_production=production,
    )
    if all_rows:
        row_ids = dataset_row_ids(dataset, exclude=row_ids, cap=MAX_IMPORT_SOURCES)
    if len(row_ids) > MAX_IMPORT_SOURCES:
        raise too_many(EvidenceImport.SourceKind.DATASET)
    if not row_ids:
        raise HostedHarnessError(
            "evidence_selection_empty", "No rows are picked.", status_code=400
        )
    evidence = import_rows(dataset, columns, row_ids[:DRAFT_BATCH])
    fields = (settings or ImportSettings()).fields()
    fields["goal"] = EvidenceImport.Goal.REPRODUCE
    repeat_reads = read_repeat_candidates(
        environment.id,
        keys=[(EvidenceImport.SourceKind.DATASET, dataset.id, one) for one in row_ids],
        evidence=evidence,
    )
    with transaction.atomic():
        environment = lock_import_environment(environment.id)
        evidence_import = EvidenceImport.objects.create(
            organization_id=environment.organization_id,
            workspace_id=environment.workspace_id,
            environment=environment,
            dataset=dataset,
            dataset_columns=columns.model_dump(mode="json"),
            agent_version_id=environment.agent_version_id,
            source_kind=EvidenceImport.SourceKind.DATASET,
            declared_production=production,
            created_by=user,
            **fields,
        )
        _store_cases(
            evidence_import,
            [
                _case(
                    evidence_import,
                    position,
                    row_id,
                    evidence.get(row_id),
                    missing=ROW_NOT_FOUND,
                )
                if position < DRAFT_BATCH
                else _unread(evidence_import, position, row_id)
                for position, row_id in enumerate(row_ids)
            ],
            reads=repeat_reads,
        )
    return evidence_import, evidence


def _check_columns(dataset: Dataset, columns: DatasetColumns) -> None:
    """Refuses a picked column the dataset does not have, and one whose cells
    are audio, images or documents: an import reads text only."""
    picked: dict[str, list[UUID]] = {
        "conversation": [columns.conversation],
        "labels": columns.labels,
        "expected": [columns.expected] if columns.expected is not None else [],
        **{role: getattr(columns, role) for role in FACT_ROLES},
    }
    live = dataset_columns(dataset, [one for ids in picked.values() for one in ids])
    for role, ids in picked.items():
        for column_id in map(str, ids):
            column = live.get(column_id)
            if column is None:
                raise HostedHarnessError(
                    "dataset_column_not_found",
                    "A picked column is no longer in this dataset; pick the "
                    "columns again",
                    details={"column": role},
                )
            if column.data_type in MEDIA_TYPES:
                raise HostedHarnessError(
                    "dataset_column_media",
                    f'Column "{column.name}" holds {column.data_type}, not text: '
                    "rows whose conversation is only audio cannot be imported yet",
                    details={"column": role},
                )


@dataclass(frozen=True)
class TranscriptInput:
    """One transcript as a person pasted or uploaded it."""

    name: str
    form: Format
    text: str


def create_transcript_import(
    *,
    environment: HostedHarnessJob,
    transcripts: list[TranscriptInput],
    production: bool,
    user,
    settings: ImportSettings | None = None,
) -> EvidenceImport:
    """Store ``transcripts`` as an import for ``environment``, one case each.
    Only their redacted text is stored, cut to the import's size, and it lives
    until the import is deleted. ``production`` is what the person said about
    where they come from. A transcript that cannot be read refuses the whole
    import, naming it and its line. Each case is known by the transcript's own
    id when its JSON has one, else by its name, redacted."""
    parsed = [_parsed(number, one) for number, one in enumerate(transcripts, 1)]
    require_production_scenarios_allowed(
        environment,
        source_kind=EvidenceImport.SourceKind.TRANSCRIPT,
        declared_production=production,
    )
    stored, redaction = stored_transcripts(
        [(one.name, read) for one, read in zip(transcripts, parsed, strict=True)]
    )
    own_ids = redacted_texts([_own_id(one) for one in transcripts])
    # A transcript has no source to match, only its conversation: a case of the
    # environment holding the same one is a repeat, whatever its source.
    repeat_reads = read_repeat_candidates(
        environment.id,
        digests=[
            content_digest(transcript_evidence(one, f"transcript-{position + 1}"))
            for position, one in enumerate(stored)
        ],
    )
    with transaction.atomic():
        environment = lock_import_environment(environment.id)
        evidence_import = EvidenceImport.objects.create(
            organization_id=environment.organization_id,
            workspace_id=environment.workspace_id,
            environment=environment,
            agent_version_id=environment.agent_version_id,
            source_kind=EvidenceImport.SourceKind.TRANSCRIPT,
            declared_production=production,
            redaction=redaction.model_dump(mode="json"),
            created_by=user,
            **(settings or ImportSettings()).fields(),
        )
        _store_cases(
            evidence_import,
            [
                EvidenceImportCase(
                    evidence_import=evidence_import,
                    position=position,
                    source_id=(source_id := f"transcript-{position + 1}"),
                    source_ref=(own_id or one.name)[:SOURCE_REF_CHARS],
                    content_digest=content_digest(
                        evidence := transcript_evidence(one, source_id)
                    ),
                    parts=evidence_parts(evidence_import, evidence),
                    transcript=one.model_dump(mode="json"),
                )
                for position, (one, own_id) in enumerate(
                    zip(stored, own_ids, strict=True)
                )
            ],
            reads=repeat_reads,
        )
        _add_variants(evidence_import)
    return evidence_import


# Where a transcript's JSON names its conversation, in this order.
_OWN_ID_KEYS = ("id", "conversation_id", "ticket_id")
SOURCE_REF_CHARS = 255


def _own_id(transcript: TranscriptInput) -> str:
    """The id a JSON transcript gives itself at its top level; blank when it
    gives none."""
    if transcript.form != "json":
        return ""
    try:
        body = json.loads(transcript.text.removeprefix("﻿"))
    except ValueError:
        return ""
    if not isinstance(body, dict):
        return ""
    found = next(
        (body[key] for key in _OWN_ID_KEYS if isinstance(body.get(key), str | int)),
        "",
    )
    return str(found).strip()


def _parsed(number: int, transcript: TranscriptInput) -> ParsedTranscript:
    try:
        return parse_transcript(transcript.text, transcript.form)
    except TranscriptError as error:
        raise HostedHarnessError(
            "transcript_unreadable",
            f"Transcript {number} ({transcript.name}): {error}",
            details={"transcript": number, "line": error.line},
        ) from None


def _case(
    evidence_import: EvidenceImport,
    position: int,
    source_id: str,
    evidence: SourceEvidence | None,
    *,
    missing: str = SOURCE_NOT_FOUND,
) -> EvidenceImportCase:
    case = EvidenceImportCase(
        evidence_import=evidence_import, position=position, source_id=source_id
    )
    read_into(evidence_import, case, evidence, missing=missing)
    return case


def read_into(
    evidence_import: EvidenceImport,
    case: EvidenceImportCase,
    evidence: SourceEvidence | None,
    *,
    missing: str = SOURCE_NOT_FOUND,
) -> None:
    """Record on ``case`` what its source held when it was read: its parts and
    fingerprints, or unavailable when there was nothing to read."""
    if evidence is None:
        case.status = EvidenceImportCase.Status.UNAVAILABLE
        case.reason = missing
        case.parts = {}
        return
    case.digest = evidence_digest(evidence)
    case.content_digest = content_digest(evidence)
    case.parts = evidence_parts(evidence_import, evidence)


def lock_import_environment(environment_id) -> HostedHarnessJob:
    """The environment, read again and held until the transaction commits, so two
    imports of one source made at once cannot both propose it, and a discard waits
    for either. Refused once it is deleted or being deleted: what the request read
    may predate that, and one deleted while it runs only stops later, with nothing
    to delete what an import stores meanwhile."""
    locked = (
        HostedHarnessJob.no_workspace_objects.select_for_update(of=("self",))
        .filter(id=environment_id)
        .first()
    )
    if locked is None or locked.cancel_reason == DELETE_CANCEL_REASON:
        raise HostedHarnessError(
            "environment_not_found", "Environment not found", status_code=404
        )
    return locked


# Cases one already in the environment repeats: still to draft or add, or added.
# A blocked case is not repeated: importing its source again is how a person
# retries it, and the new case supersedes it (``_store_cases``).
_REPEATED_STATUSES = (
    EvidenceImportCase.Status.PENDING,
    EvidenceImportCase.Status.QUEUED,
    EvidenceImportCase.Status.DRAFTED,
    EvidenceImportCase.Status.ADDED,
)


def _stale_drafts(environment: HostedHarnessJob) -> Q:
    """Drafted cases add-to-suite refuses: drafted on an environment that changed
    since. Drafting takes only waiting cases, so importing the source again is how
    such a case is drafted anew, and it is not one a new import repeats."""
    current = (
        drafts.fresh_draft(environment, "environment")
        or environment.environment_version
    )
    if current is None:
        return Q(pk__in=[])
    return Q(status=EvidenceImportCase.Status.DRAFTED) & ~Q(
        environment_hash=current.hash
    )


def _gone_from_suite(environment: HostedHarnessJob) -> Q:
    """Added cases whose scenario the suite no longer holds: the unsaved change they
    were added in was discarded, or the scenario was removed since. Importing the
    source again is how such a case comes back, so it is not one a new import
    repeats."""
    draft = drafts.fresh_draft(environment, "suite")
    if draft is not None:
        held = {
            str(one["scenario_key"])
            for one in (draft.documents or {}).get("scenarios") or []
            if isinstance(one, dict) and one.get("scenario_key")
        }
    else:
        held = set(
            HarnessSuiteMember.no_workspace_objects.filter(
                suite_version_id=environment.suite_version_id
            ).values_list("scenario_key", flat=True)
        )
    return Q(status=EvidenceImportCase.Status.ADDED) & ~Q(scenario_key__in=held)


def sources_awaiting_review(
    environment: HostedHarnessJob,
    *,
    project: Project,
    source_kind: SourceKind,
    source_ids: list[str],
) -> set[str]:
    """Those of ``source_ids`` (Observe sources of ``project``) that another import
    of ``environment`` still drafts or reviews: a case of the same source waiting
    to be drafted, or drafted on the environment as it is. Read from the cases
    alone, without their fingerprints, so a source that changed since, one whose
    fingerprint is blank, or Observe being unreachable never hides one. Ask it
    before importing: an import retires a waiting case whose source changed."""
    return set(
        EvidenceImportCase.no_workspace_objects.filter(
            evidence_import__environment_id=environment.id,
            evidence_import__deleted=False,
            evidence_import__source_kind=source_kind,
            evidence_import__project_id=project.id,
            source_id__in=source_ids,
            status__in=(
                EvidenceImportCase.Status.PENDING,
                EvidenceImportCase.Status.QUEUED,
                EvidenceImportCase.Status.DRAFTED,
            ),
            duplicate_of__isnull=True,
        )
        .exclude(_stale_drafts(environment))
        .values_list("source_id", flat=True)
    )


def _source_key(
    evidence_import: EvidenceImport,
    source_id: str,
    *,
    case: EvidenceImportCase | None = None,
) -> tuple | None:
    """What names one source across imports: an Observe session, call, or trace
    by its project and id (including Error Feed cases via their ``source_unit``),
    a dataset row by its dataset and id, or a failing case by its run and id.
    A transcript has no source to name."""
    kind = evidence_import.source_kind
    if kind == EvidenceImport.SourceKind.TRANSCRIPT:
        return None
    if kind == EvidenceImport.SourceKind.FAILING_CASE:
        run_id = case.source_run_id if case is not None else None
        return ("failing_case", run_id, source_id)
    if kind == EvidenceImport.SourceKind.ERROR_FEED:
        unit = _feed_unit(case.source_unit if case is not None else "")
        return (unit, evidence_import.project_id, source_id)
    scope = (
        evidence_import.dataset_id
        if kind == EvidenceImport.SourceKind.DATASET
        else evidence_import.project_id
    )
    return (kind, scope, source_id)


def _feed_unit(unit: str) -> str:
    """The Observe unit an Error Feed case reads its source as."""
    return unit if unit in ("session", "call", "trace") else "trace"


def source_keys(
    evidence_import: EvidenceImport, cases: Iterable[EvidenceImportCase]
) -> list[tuple]:
    """What names the source of each of ``cases`` (``_source_key``), for
    ``read_repeat_candidates``: the originals of a generated variant are never
    repeats, so only the cases that are sources themselves are named."""
    return [
        key
        for case in cases
        if case.variant == 0
        and (key := _source_key(evidence_import, case.source_id, case=case))
    ]


def _same_source(keyed) -> Q:
    """The cases of the sources ``keyed`` names (``_source_key``): a dataset row by
    its dataset, a failing case by its run, an Observe source by its project, in a
    direct import of it or an Error Feed import of the same unit."""
    same_source = Q()
    for kind, scope, source_id in keyed:
        if kind == EvidenceImport.SourceKind.DATASET:
            same_source |= Q(
                evidence_import__source_kind=kind,
                evidence_import__dataset_id=scope,
                source_id=source_id,
            )
        elif kind == EvidenceImport.SourceKind.FAILING_CASE:
            same_source |= Q(
                evidence_import__source_kind=kind,
                source_run_id=scope,
                source_id=source_id,
            )
        else:
            # Match both direct Observe imports and Error Feed imports of the same Observe source.
            same_source |= Q(
                evidence_import__project_id=scope,
                source_id=source_id,
            ) & (
                Q(evidence_import__source_kind=kind)
                | Q(
                    evidence_import__source_kind=EvidenceImport.SourceKind.ERROR_FEED,
                    source_unit=kind,
                )
            )
    return same_source


@dataclass
class RepeatReads:
    """What the sources of cases a new case may repeat hold now, by case id: a
    source that is gone reads as None. ``failed`` holds the cases whose source
    could not be read. Read before the environment's lock is taken, so a slow read
    of Observe never holds it (``read_repeat_candidates``)."""

    evidence: dict[Any, SourceEvidence | None] = field(default_factory=dict)
    failed: set[Any] = field(default_factory=set)


def _read_originals(
    originals: Iterable[EvidenceImportCase], reads: RepeatReads
) -> None:
    """Read each import's originals from its own source, as it was imported. An
    Observe read that fails is best effort: its originals count as changed."""
    by_import = defaultdict(list)
    for case in originals:
        by_import[case.evidence_import_id].append(case)
    for group in by_import.values():
        owner = group[0].evidence_import
        if owner.source_kind == EvidenceImport.SourceKind.DATASET:
            current = current_evidence(owner, group)
        else:
            try:
                with transaction.atomic():
                    current = current_evidence(owner, group)
            except Exception as exc:  # noqa: BLE001 - historical Observe reads are best effort
                logger.warning(
                    "evidence_observe_read_failed",
                    import_id=str(owner.id),
                    error_type=type(exc).__name__,
                )
                reads.failed.update(case.id for case in group)
                continue
        for case in group:
            reads.evidence[case.id] = current.get(case.source_id)


def _needs_read(case: EvidenceImportCase) -> bool:
    """Whether a held case's source is read again to tell if it changed: a source
    not read yet has no fingerprint to go stale, and a transcript is stored."""
    return (
        case.evidence_import.source_kind != EvidenceImport.SourceKind.TRANSCRIPT
        and case.parts is not None
    )


def read_repeat_candidates(
    environment_id,
    *,
    keys: Iterable[tuple] = (),
    evidence: Mapping[str, SourceEvidence | None] | None = None,
    digests: Iterable[str] = (),
    exclude_ids: Iterable[Any] = (),
) -> RepeatReads:
    """Read, outside the environment's lock, what the sources of the environment's
    cases hold now, for each case a new case could repeat: one of the same source
    (``keys``, as ``_source_key`` names them: the source's kind, its project,
    dataset or run, and its id), or of the same conversation (``digests``, and the
    content digest of each of ``evidence``). It reads the cases ``_held`` would
    hold for them, and no other: the same source scope, and without the drafts
    gone stale and the added cases gone from the suite, as the environment is now.
    Storing cases under the lock tells a repeat from a case whose source changed
    with these, and reads nothing itself.

    A copy of a candidate, in another import, is read here too: a discard or a
    rejection of the candidate's import may promote it to a case to draft before
    the lock is taken, and it is then held like the candidate was.

    A case with no read here is taken as unchanged under the lock, for want of a
    read. Three kinds remain: one that became a candidate after this read (saved,
    or unrejected); one this read left out as a stale draft or an added case gone
    from the suite, which the environment has since made current; and a copy
    promoted that way after this read whose original was not a candidate here
    (one left out as the second kind, say). ``exclude_ids`` are cases to leave
    out, as ``_held``'s ``leaving``. Call it before taking the lock, or in a
    transaction that has not locked it."""
    wanted = {one for one in digests if one}
    wanted.update(
        digest
        for one in (evidence or {}).values()
        if one is not None and (digest := content_digest(one))
    )
    keyed = set(keys)
    reads = RepeatReads()
    if not keyed and not wanted:
        return reads
    environment = HostedHarnessJob.no_workspace_objects.filter(
        id=environment_id
    ).first()
    if environment is None:
        return reads
    leaving = list(exclude_ids)
    originals = list(
        EvidenceImportCase.objects.filter(
            _same_source(keyed) | Q(content_digest__in=wanted),
            evidence_import__environment_id=environment_id,
            evidence_import__deleted=False,
            status__in=_REPEATED_STATUSES,
            duplicate_of__isnull=True,
            variant=0,
        )
        .exclude(pk__in=leaving)
        .exclude(_stale_drafts(environment))
        .exclude(_gone_from_suite(environment))
        .select_related("evidence_import")
        .order_by("evidence_import__created_at", "position")
    )
    # The copies of those, in other imports: a discard or a rejection of the
    # original's import may promote one to a case to draft before the lock is
    # taken, and under the lock it is then an original like these.
    import_of = {case.id: case.evidence_import_id for case in originals}
    promotable = (
        EvidenceImportCase.objects.filter(
            duplicate_of__in=list(import_of),
            status=EvidenceImportCase.Status.DUPLICATE,
            evidence_import__environment_id=environment_id,
            evidence_import__deleted=False,
            variant=0,
        )
        .exclude(pk__in=leaving)
        .select_related("evidence_import")
        .order_by("evidence_import__created_at", "position")
    )
    copies = [
        case
        for case in promotable
        if case.duplicate_of_id is not None
        and case.evidence_import_id != import_of[case.duplicate_of_id]
    ]
    _read_originals(
        [case for case in [*originals, *copies] if _needs_read(case)], reads
    )
    return reads


def read_promotion_candidates(
    evidence_import: EvidenceImport,
    *,
    case_ids: Iterable[Any] | None = None,
    open_only: bool = False,
    exclude_case_ids: Iterable[Any] = (),
) -> RepeatReads:
    """Read, outside the environment's lock, what the sources of every case
    involved in promoting copies of ``evidence_import``'s departing cases hold
    now:

    - live originals that ``_held`` may relink a promoted copy to (plus their
      own promotable copies, via ``read_repeat_candidates``), so a stale
      original is told from a current one without reading under the lock; and
    - copies of the same source with competing fingerprints, so
      ``_promotion_candidates`` can pick the current version without reading
      under the lock.

    A copy or original that became a candidate after this read has no entry
    here and is taken as unchanged under the lock, as on the import path."""
    cases = EvidenceImportCase.objects.filter(evidence_import=evidence_import)
    if case_ids is not None:
        leaving_qs = cases.filter(
            id__in=list(case_ids),
            status__in=(
                EvidenceImportCase.Status.DRAFTED,
                EvidenceImportCase.Status.BLOCKED,
            ),
        )
    elif open_only:
        leaving_qs = cases.filter(status__in=OPEN_CASE_STATUSES)
    elif cases.filter(status=EvidenceImportCase.Status.ADDED).exists():
        leaving_qs = cases.filter(status__in=OPEN_CASE_STATUSES)
    else:
        leaving_qs = cases
    excluded = list(exclude_case_ids)
    if excluded:
        leaving_qs = leaving_qs.exclude(id__in=excluded)
    leaving_ids = list(leaving_qs.values_list("id", flat=True))
    if not leaving_ids:
        return RepeatReads()
    candidates = (
        EvidenceImportCase.objects.filter(
            duplicate_of_id__in=leaving_ids,
            evidence_import__deleted=False,
        )
        .exclude(evidence_import=evidence_import)
        .select_related("evidence_import")
        .order_by("evidence_import__created_at", "position")
    )
    duplicates = [
        case
        for case in candidates
        if str(case.id) not in _relinked_on_reject(case.evidence_import)
    ]
    if not duplicates:
        return RepeatReads()
    keys = {
        key
        for case in duplicates
        if (key := _source_key(case.evidence_import, case.source_id, case=case))
    }
    digests = {case.content_digest for case in duplicates if case.content_digest}
    reads = read_repeat_candidates(
        evidence_import.environment_id,
        keys=keys,
        digests=digests,
        exclude_ids=leaving_ids,
    )
    groups: dict[Any, list[EvidenceImportCase]] = defaultdict(list)
    for case in duplicates:
        key = _source_key(case.evidence_import, case.source_id, case=case)
        groups[key or case.id].append(case)
    competing = [
        case
        for group in groups.values()
        if len({case.digest for case in group}) > 1
        for case in group
        if case.id not in reads.evidence and case.id not in reads.failed
    ]
    if competing:
        _read_originals(competing, reads)
    return reads


@dataclass
class _Held:
    """The environment's cases holding the source or the conversation of a new
    case, earliest first, by source key and by content digest."""

    by_source: dict[tuple, list[EvidenceImportCase]]
    by_digest: dict[str, list[EvidenceImportCase]]
    superseded: set = field(default_factory=set)

    def of(
        self, evidence_import: EvidenceImport, case: EvidenceImportCase
    ) -> list[EvidenceImportCase]:
        """The held cases ``case`` repeats: by its source, else by its content."""
        key = _source_key(evidence_import, case.source_id, case=case)
        return (self.by_source.get(key) if key else None) or self.by_digest.get(
            case.content_digest, []
        )


def _held(
    evidence_import: EvidenceImport,
    cases: list[EvidenceImportCase],
    statuses,
    *,
    leaving=(),
    reads: RepeatReads | None = None,
    fail_closed_unreadable: bool = False,
) -> _Held:
    """The environment's cases in ``statuses`` (in imports still kept, no repeat
    themselves, no stale draft, and no added case the suite no longer holds) that
    hold the source or the conversation of
    ``cases``. Whether a held case's source changed since is told from ``reads``,
    made before the environment's lock (``read_repeat_candidates``, which reads
    the same cases); without them each source is read here, so a caller that
    holds the lock passes them. A held case with no read in them is taken as
    unchanged: one saved or unrejected since the read, one the read left out as a
    stale draft or an added case gone from the suite that the environment has
    made current since, and a duplicate a discard or a rejection promoted to a
    case to draft since, whose original was not read as a candidate."""
    held = _Held(by_source={}, by_digest={})
    digests = {case.content_digest for case in cases if case.content_digest}
    keyed = {
        key
        for case in cases
        if (key := _source_key(evidence_import, case.source_id, case=case))
    }
    if not digests and not keyed:
        return held
    found = (
        EvidenceImportCase.objects.filter(
            _same_source(keyed) | Q(content_digest__in=digests),
            evidence_import__environment_id=evidence_import.environment_id,
            evidence_import__deleted=False,
            status__in=statuses,
            duplicate_of__isnull=True,
            # A generated variant shares its source by design: never a repeat.
            variant=0,
        )
        .exclude(pk__in=leaving)
        .exclude(_stale_drafts(evidence_import.environment))
        .exclude(_gone_from_suite(evidence_import.environment))
        .select_related("evidence_import")
        .order_by("evidence_import__created_at", "position")
    )
    # A blocked case is superseded by a retry even if the source was repaired.
    # Only originals that would hold a new case need a fresh fingerprint.
    stale: set[Any] = set()
    if statuses == _REPEATED_STATUSES:
        # A source not read yet has no fingerprint to go stale: it holds its
        # source until its batch reads it.
        originals = [case for case in found if _needs_read(case)]
        if reads is None:
            # No read made ahead: every lock-holding caller passes ``reads``,
            # so this fallback is only for callers holding no lock.
            if originals:
                logger.warning(
                    "evidence_held_read_without_preread",
                    environment_id=str(evidence_import.environment_id),
                    import_id=str(evidence_import.id),
                    originals=len(originals),
                )
            reads = RepeatReads()
            _read_originals(originals, reads)
        for original in originals:
            if original.id in reads.failed:
                if not fail_closed_unreadable:
                    stale.add(original.id)
                continue
            if original.id not in reads.evidence:
                # Not read ahead: a case saved since, whose fingerprint is as fresh
                # as a read now would take; one brought back to a repeated status
                # since (an unrejected draft), whose fingerprint may be old; one the
                # read left out as stale or gone from the suite that is current now;
                # or a duplicate a discard or a rejection promoted to a case to
                # draft since (read ahead when its original was a candidate, but not
                # when it was not). Nothing is read under the lock, so it is taken
                # as unchanged.
                continue
            source = reads.evidence[original.id]
            if (
                source is None
                or not original.digest
                or evidence_digest(source) != original.digest
            ):
                stale.add(original.id)
                owner = original.evidence_import
                if (
                    original.status == EvidenceImportCase.Status.PENDING
                    and _source_key(owner, original.source_id, case=original) in keyed
                ):
                    held.superseded.add(original.id)
    for case in found:
        if case.id in stale:
            continue
        if key := _source_key(case.evidence_import, case.source_id, case=case):
            held.by_source.setdefault(key, []).append(case)
        if case.content_digest:
            held.by_digest.setdefault(case.content_digest, []).append(case)
    return held


def _store_cases(
    evidence_import: EvidenceImport,
    cases: list[EvidenceImportCase],
    *,
    reads: RepeatReads | None = None,
) -> None:
    """Saves ``cases``, each one the environment already holds marked a duplicate
    of that case: the same source, or the same conversation (content digest), in
    an open or added case of another import, or earlier in this one. The case it
    repeats is proposed once and keeps it as one more source. A new case that
    retries a blocked one (the same source or conversation, matched the same way,
    whatever the kind of either source) supersedes it: the blocked case is
    discarded as retried, only once the new case is saved, and the cases that
    repeated it repeat the new case instead. Run in the caller's transaction,
    under the environment's lock: ``reads`` (``read_repeat_candidates``, made
    before the lock) says whether a held case's source changed, so no source is
    read under the lock. Without them each is read there."""
    readable = [
        case for case in cases if case.status == EvidenceImportCase.Status.PENDING
    ]
    repeated = _held(evidence_import, readable, _REPEATED_STATUSES, reads=reads)
    blocked = _held(evidence_import, readable, (EvidenceImportCase.Status.BLOCKED,))
    # Each blocked case retried, and the new case that retries it.
    retried: dict = {}
    for case in readable:
        if originals := repeated.of(evidence_import, case):
            case.status = EvidenceImportCase.Status.DUPLICATE
            case.duplicate_of_id = originals[0].id
            continue
        if case.content_digest:
            repeated.by_digest[case.content_digest] = [case]
        for old in blocked.of(evidence_import, case):
            retried.setdefault(old.id, case.id)
    EvidenceImportCase.objects.bulk_create(cases)
    if repeated.superseded:
        EvidenceImportCase.objects.filter(id__in=repeated.superseded).update(
            status=EvidenceImportCase.Status.DISCARDED,
            reason=RETRIED_LATER,
            updated_at=timezone.now(),
        )
    if not retried:
        return
    now = timezone.now()
    EvidenceImportCase.objects.filter(
        id__in=retried, status=EvidenceImportCase.Status.BLOCKED
    ).update(
        status=EvidenceImportCase.Status.DISCARDED,
        reason=RETRIED_LATER,
        updated_at=now,
    )
    # "Already imported" never points at a discarded case: a case that repeated the
    # blocked one now repeats its retry, and counts as one more source of it.
    for old, new in retried.items():
        EvidenceImportCase.objects.filter(duplicate_of_id=old).update(
            duplicate_of_id=new, updated_at=now
        )


def _clear_pending_reproduction(case_ids: Iterable[Any], now: Any) -> None:
    """Clear in-flight reproduction status when cases leave DRAFTED."""
    ids = list(case_ids)
    if not ids:
        return
    EvidenceImportCase.objects.filter(
        id__in=ids,
        reproduction__status__in=("pending", "running"),
    ).update(reproduction=None, updated_at=now)


def discard_evidence_import(
    evidence_import: EvidenceImport,
    *,
    stop_builder: bool = False,
    promotion_reads: RepeatReads | None = None,
) -> bool:
    """Discard what a person no longer wants of ``evidence_import``. Nothing of
    it added: the import is deleted, and a transcript's stored text with it.
    Some of it added: only its cases not added are discarded, so the added
    scenarios keep their provenance, and the import counts as finished. Refused
    while the builder drafts its cases unless Stop retires it in this transaction.
    Returns whether the import was deleted.

    Under the environment's lock first, as creating an import and adding to the
    suite take it: an import made meanwhile never repeats a case being discarded,
    and a case added meanwhile is seen as added. ``promotion_reads`` are read
    ahead before taking the lock (``read_promotion_candidates``); a caller that
    already holds a lock passes them in."""
    reads = (
        promotion_reads
        if promotion_reads is not None
        else read_promotion_candidates(evidence_import)
    )
    with transaction.atomic():
        lock_import_environment(evidence_import.environment_id)
        locked = EvidenceImport.no_workspace_objects.select_for_update().get(
            id=evidence_import.id
        )
        if stop_builder:
            stop_drafting(locked)
        elif locked.drafting_job_id is not None:
            raise HostedHarnessError(
                "evidence_drafting_busy",
                "This import's cases are being drafted; discard it once drafting ends",
                status_code=409,
            )
        cases = EvidenceImportCase.objects.filter(evidence_import=locked)
        list(cases.select_for_update(of=("self",)).values_list("id", flat=True))
        if not cases.filter(status=EvidenceImportCase.Status.ADDED).exists():
            _promote_duplicates(locked, cases, reads=reads)
            locked.delete()
            return True
        leaving = cases.filter(status__in=OPEN_CASE_STATUSES)
        _promote_duplicates(locked, leaving, reads=reads)
        now = timezone.now()
        leaving_ids = list(leaving.values_list("id", flat=True))
        leaving.update(status=EvidenceImportCase.Status.DISCARDED, updated_at=now)
        _clear_pending_reproduction(leaving_ids, now)
        return False


def discard_open_cases(
    evidence_import: EvidenceImport,
    *,
    promotion_reads: RepeatReads | None = None,
) -> None:
    """Discard the import's cases still to draft, add or retry, and keep the import
    with what it added and what it repeats: a person kept only some of its drafts, or
    its drafts can go no further. Under the environment's lock, as a discard is;
    ``promotion_reads`` are read before the lock (``read_promotion_candidates``)."""
    reads = (
        promotion_reads
        if promotion_reads is not None
        else read_promotion_candidates(evidence_import, open_only=True)
    )
    with transaction.atomic():
        lock_import_environment(evidence_import.environment_id)
        leaving = EvidenceImportCase.objects.filter(
            evidence_import=evidence_import, status__in=OPEN_CASE_STATUSES
        )
        list(leaving.select_for_update(of=("self",)).values_list("id", flat=True))
        _promote_duplicates(evidence_import, leaving, reads=reads)
        now = timezone.now()
        leaving_ids = list(leaving.values_list("id", flat=True))
        leaving.update(status=EvidenceImportCase.Status.DISCARDED, updated_at=now)
        _clear_pending_reproduction(leaving_ids, now)


def redraft_stale_cases(evidence_import: EvidenceImport) -> None:
    """Send the import's drafts made on an environment that changed since back to
    wait for drafting, without their draft; every other case stays as it is.
    Under the environment's lock, as a discard is."""
    with transaction.atomic():
        environment = lock_import_environment(evidence_import.environment_id)
        stale = EvidenceImportCase.objects.filter(
            _stale_drafts(environment), evidence_import=evidence_import
        )
        now = timezone.now()
        stale_ids = list(stale.values_list("id", flat=True))
        stale.update(
            status=EvidenceImportCase.Status.PENDING,
            scenario_key="",
            scenario_name="",
            proposal_object_key="",
            environment_hash="",
            new_sub_goals=[],
            draft_notes=None,
            updated_at=now,
        )
        _clear_pending_reproduction(stale_ids, now)


def _promotion_candidates(duplicates: list[EvidenceImportCase], *, reads: RepeatReads):
    """Choose one version per source before replacing any departing originals.

    Only competing fingerprints need a source read, supplied in ``reads``
    (``read_promotion_candidates``, made before the environment's lock). A
    competing copy with no read in ``reads`` does not match here, falling back
    to the earliest copy as when an Observe read fails."""
    groups: dict[Any, list[EvidenceImportCase]] = defaultdict(list)
    for case in duplicates:
        key = _source_key(case.evidence_import, case.source_id, case=case)
        groups[key or case.id].append(case)

    matching: set[Any] = set()
    for group in groups.values():
        if len({case.digest for case in group}) <= 1:
            continue
        for case in group:
            if case.id in reads.failed or case.id not in reads.evidence:
                continue
            source = reads.evidence[case.id]
            if source is not None and evidence_digest(source) == case.digest:
                matching.add(case.id)
    for group in groups.values():
        preferred = next((case for case in group if case.id in matching), group[0])
        yield preferred, group


def _promote_duplicates(
    evidence_import: EvidenceImport,
    leaving,
    *,
    reads: RepeatReads,
    relink_own_repeats: bool = False,
    undo_records: dict[str, dict[str, Any]] | None = None,
) -> set[str]:
    """Relink repeats or promote a copy, returning the original ids it replaced.

    With ``relink_own_repeats`` (a rejection, which keeps the import), the import's
    own repeats of a case another import's copy replaced repeat that copy from then
    on, so adding it records their sources too. A discard takes them away with the
    import. An own repeat is never promoted: its import rejected that conversation,
    and a later discard of the copy's import relinks it, at most, but never makes
    it a case to draft. A repeat is relinked only to a case holding the same
    conversation, or to the copy this promotion made the case to draft.

    ``reads`` (``read_promotion_candidates``, made before the environment's lock)
    tells whether held originals or competing copies changed, so nothing is read
    from Observe, datasets or failing runs under the lock."""
    candidates = (
        EvidenceImportCase.objects.select_for_update(of=("self",))
        .filter(duplicate_of__in=leaving)
        .exclude(evidence_import=evidence_import)
        .filter(evidence_import__deleted=False)
        .select_related("evidence_import")
        .order_by("evidence_import__created_at", "position")
    )
    duplicates, rejected_repeats = [], []
    for case in candidates:
        if str(case.id) in _relinked_on_reject(case.evidence_import):
            rejected_repeats.append(case)
        else:
            duplicates.append(case)
    by_import = defaultdict(list)
    for case in duplicates:
        by_import[case.evidence_import_id].append(case)
    held = {
        owner: _held(
            cases[0].evidence_import,
            cases,
            _REPEATED_STATUSES,
            leaving=leaving,
            reads=reads,
        )
        for owner, cases in by_import.items()
    }
    by_departing: dict[Any, Any] = {}
    by_digest: dict[Any, Any] = {}
    promoted_from: dict[Any, Any] = {}
    replaced = set()
    promoted = set()
    now = timezone.now()
    for preferred, group in _promotion_candidates(duplicates, reads=reads):
        current = held[preferred.evidence_import_id].of(
            preferred.evidence_import, preferred
        )
        first = (
            current[0]
            if current
            else by_digest.get(preferred.content_digest)
            or by_departing.get(preferred.duplicate_of_id)
            or preferred
        )
        by_departing.setdefault(preferred.duplicate_of_id, first)
        if preferred.content_digest:
            by_digest.setdefault(preferred.content_digest, first)
        if first is preferred:
            promoted_from[first.id] = first.duplicate_of_id
        for case in group:
            original_id = case.duplicate_of_id
            if first is case:
                replaced.add(str(original_id))
                promoted.add(case.id)
                case.status = EvidenceImportCase.Status.PENDING
                case.duplicate_of_id = None
            else:
                case.duplicate_of_id = first.id
            case.updated_at = now
            case.save(update_fields=["status", "duplicate_of", "updated_at"])
            if undo_records is not None and original_id is not None:
                if first is case:
                    undo_records.setdefault(str(original_id), {})["promoted"] = [
                        str(case.id),
                        _promotion_revision(case),
                    ]
                elif promoted_from.get(first.id) != original_id:
                    links = undo_records.setdefault(str(original_id), {}).setdefault(
                        "relinked", {}
                    )
                    links.setdefault(str(first.id), []).append(str(case.id))
    # Repeats a Reject relinked stay repeats: they follow a replacement of the
    # same conversation, or keep pointing where they did.
    for case in rejected_repeats:
        original_id = case.duplicate_of_id
        replacement = by_departing.get(original_id)
        if replacement is not None and _same_conversation(replacement, case, promoted):
            case.duplicate_of_id = replacement.id
            case.updated_at = now
            case.save(update_fields=["duplicate_of", "updated_at"])
            if (
                undo_records is not None
                and original_id is not None
                and promoted_from.get(replacement.id) != original_id
            ):
                links = undo_records.setdefault(str(original_id), {}).setdefault(
                    "relinked", {}
                )
                links.setdefault(str(replacement.id), []).append(str(case.id))
    if relink_own_repeats and by_departing:
        own_repeats = (
            EvidenceImportCase.objects.select_for_update(of=("self",))
            .filter(
                evidence_import=evidence_import,
                duplicate_of__in=list(by_departing),
            )
            .exclude(id__in=leaving)
        )
        relinked = []
        for case in own_repeats:
            original_id = case.duplicate_of_id
            replacement = by_departing[original_id]
            if not _same_conversation(replacement, case, promoted):
                continue
            case.duplicate_of_id = replacement.id
            case.updated_at = now
            case.save(update_fields=["duplicate_of", "updated_at"])
            relinked.append(str(case.id))
            if undo_records is not None and original_id is not None:
                rec = undo_records.setdefault(str(original_id), {})
                rec.setdefault("own_relinked", []).append(str(case.id))
                if promoted_from.get(replacement.id) != original_id:
                    links = rec.setdefault("relinked", {})
                    links.setdefault(str(replacement.id), []).append(str(case.id))
        if relinked:
            evidence_import.refresh_from_db(using="default", fields=["selection"])
            selection = evidence_import.selection or {}
            evidence_import.selection = {
                **selection,
                _RELINKED_ON_REJECT: sorted(
                    set(selection.get(_RELINKED_ON_REJECT, [])) | set(relinked)
                ),
            }
            evidence_import.save(update_fields=["selection", "updated_at"])
    return replaced


def _same_conversation(replacement, case, promoted) -> bool:
    """Whether ``case`` may repeat ``replacement``: a case holding the same
    conversation, or, with no fingerprint to compare, the copy this promotion
    made the case to draft."""
    if replacement.content_digest and case.content_digest:
        return bool(replacement.content_digest == case.content_digest)
    return replacement.id in promoted


def _validate_add_to_suite_preconditions(
    environment: HostedHarnessJob,
    evidence_import: EvidenceImport,
    wanted: set[str],
    seen: dict[str, drafts.DraftRef],
    idempotency_key: str,
    *,
    lock_cases: bool,
) -> tuple[bool | None, list[EvidenceImportCase], Any]:
    """Validate import, idempotency, draft refs, drafted cases, and environment version."""
    locked_import = (
        EvidenceImport.no_workspace_objects.select_related("project")
        .filter(id=evidence_import.id, deleted=False)
        .first()
    )
    if locked_import is None:
        raise HostedHarnessError(
            "evidence_import_not_found",
            "Evidence import not found",
            status_code=404,
        )
    earlier = _earlier_add(environment, evidence_import, wanted, idempotency_key)
    if earlier is not None:
        return earlier, [], None
    require_import_production_scenarios_allowed(locked_import, environment=environment)
    if drafts.draft_refs(environment) != seen:
        raise HostedHarnessError(
            "draft_changed",
            "The unsaved changes moved since the review opened; look at them "
            "and add again",
            status_code=409,
        )
    cases_qs = (
        EvidenceImportCase.objects.select_for_update()
        if lock_cases
        else EvidenceImportCase.objects.all()
    )
    cases = list(
        cases_qs.filter(
            evidence_import=evidence_import,
            id__in=wanted,
            status=EvidenceImportCase.Status.DRAFTED,
        ).order_by("position")
    )
    if not wanted or len(cases) != len(wanted):
        raise HostedHarnessError(
            "evidence_case_not_drafted",
            "Only this import's drafted cases can be added",
            status_code=409,
        )
    environment_version = (
        drafts.fresh_draft(environment, "environment")
        or environment.environment_version
    )
    if environment_version is None or any(
        case.environment_hash != environment_version.hash for case in cases
    ):
        raise HostedHarnessError(
            "evidence_draft_stale",
            "The environment changed since these cases were drafted; draft them again",
            status_code=409,
        )
    return None, cases, environment_version


def add_to_suite(
    evidence_import: EvidenceImport,
    case_ids: list[str],
    *,
    expected: dict[str, drafts.DraftRef],
    idempotency_key: str,
    user,
    for_agent_fix: bool = False,
) -> bool:
    """Add the drafted scenarios of ``case_ids`` to the environment's suite, in one
    transaction under the environment's lock. ``expected`` is the unsaved changes
    the person saw; any edit since refuses. When they saw none, the suite is saved
    as well, so no open draft is left to block Fix my agent; beside other edits it
    joins the draft only, since nobody else's changes are made live for them, and
    so it does where a Save must be validated first or a validation runs. A
    refused save leaves everything as it was. The same ``idempotency_key`` repeats
    the first answer, so a retry after a lost response is not refused. Returns
    whether it was saved.

    The import is read again under the lock: a discard that committed while this
    add waited for it deletes the import and leaves its cases drafted, and nothing
    of a discarded import is added."""
    wanted = {str(case_id) for case_id in case_ids}
    seen = {
        piece: expected.get(piece, drafts.NO_DRAFT) for piece in drafts.DRAFT_PIECES
    }
    # Run cheap DB refusal checks before reading per-case proposal archives from storage,
    # then re-verify everything under the job row lock.
    pre_env = HostedHarnessJob.no_workspace_objects.select_related(
        "environment_version", "suite_version", "workspace"
    ).get(id=evidence_import.environment_id)
    earlier, pre_cases, _pre_env_version = _validate_add_to_suite_preconditions(
        pre_env, evidence_import, wanted, seen, idempotency_key, lock_cases=False
    )
    if earlier is not None:
        return earlier
    prefetched_cases: dict[str, dict[str, bytes]] = {}
    for proposal_key in dict.fromkeys(
        case.proposal_object_key for case in pre_cases if case.proposal_object_key
    ):
        prefetched_cases[proposal_key] = archives.read_archive(
            archives.get_archive(proposal_key)
        )
    with transaction.atomic():
        locked = (
            HostedHarnessJob.no_workspace_objects.select_for_update(of=("self",))
            .select_related("environment_version", "suite_version", "workspace")
            .get(id=evidence_import.environment_id)
        )
        earlier, cases, environment_version = _validate_add_to_suite_preconditions(
            locked, evidence_import, wanted, seen, idempotency_key, lock_cases=True
        )
        if earlier is not None:
            return earlier
        archive, pieces = _with_cases(
            locked,
            environment_version,
            cases,
            source_kind=evidence_import.source_kind,
            from_issue=evidence_import.source_issue_id is not None,
            prefetched_cases=prefetched_cases,
        )
        write = drafts.record_draft(
            locked,
            archive,
            origin="manual",
            user=user,
            expected=seen,
            pieces=pieces,
        )
        if write is None or write.suite is None:
            raise HostedHarnessError(
                "drafts_unavailable",
                "This environment keeps no unsaved changes, so imported cases "
                "cannot be added",
                status_code=409,
            )
        add_now = timezone.now()
        added_ids = [case.id for case in cases]
        EvidenceImportCase.objects.filter(id__in=added_ids).update(
            status=EvidenceImportCase.Status.ADDED, updated_at=add_now
        )
        _clear_pending_reproduction(added_ids, add_now)
        _label(locked, evidence_import, [case.scenario_key for case in cases])
        from simulate.services.harness_scenario_actions import live_validation

        # Where the Save cannot be made now (it must go through Validate, a validation of the defaults runs, or any
        # other refusal), the cases wait in the unsaved changes as they do beside other edits, to be saved from there.
        # The checks only skip an attempt bound to be refused; the savepoint keeps the cases whatever refuses.
        saved = (
            all(ref == drafts.NO_DRAFT for ref in seen.values())
            and (for_agent_fix or not drafts.must_validate(locked))
            and live_validation(locked) is None
        )
        if saved:
            saved = _save_added(
                locked, write, idempotency_key, user, for_agent_fix=for_agent_fix
            )
        _record_add(locked.id, evidence_import, wanted, saved, idempotency_key)
        transaction.on_commit(lambda: drafts.retire_chat_runtime(locked))
    return saved


def _save_added(
    locked: HostedHarnessJob,
    write: drafts.DraftWrite,
    idempotency_key: str,
    user,
    *,
    for_agent_fix: bool = False,
) -> bool:
    """Save the drafts the add wrote; a Save refused for now is undone alone and leaves them unsaved."""
    try:
        with transaction.atomic():
            drafts.save_drafts(
                locked,
                {
                    piece: drafts.SaveRequest(
                        expected_parent_id=draft.parent_id,
                        expected_revision=draft.revision,
                    )
                    for piece, draft in (
                        ("environment", write.environment),
                        ("suite", write.suite),
                    )
                    if draft is not None
                },
                idempotency_key=idempotency_key,
                user=user,
                for_agent_fix=for_agent_fix,
            )
    except HostedHarnessError as refused:
        if refused.status_code >= 500 or refused.code in _REFUSE_WHOLE_ADD:
            raise
        logger.info(
            "evidence_add_left_unsaved",
            environment_id=str(locked.id),
            code=refused.code,
        )
        return False
    return True


def _earlier_add(
    environment: HostedHarnessJob,
    evidence_import: EvidenceImport,
    wanted: set[str],
    idempotency_key: str,
) -> bool | None:
    """What an earlier add under ``idempotency_key`` answered, or None for a new
    key. The key cannot repeat an add of other cases."""
    metadata = (environment.payload or {}).get("metadata") or {}
    earlier = (metadata.get(EVIDENCE_ADDS) or {}).get(idempotency_key)
    if not isinstance(earlier, dict):
        return None
    if (
        earlier.get("import") != str(evidence_import.id)
        or set(earlier.get("cases") or ()) != wanted
    ):
        raise HostedHarnessError(
            "idempotency_key_reused",
            "This request key was already used to add other cases; add again",
            status_code=409,
        )
    return bool(earlier.get("saved"))


def _record_add(
    environment_id,
    evidence_import: EvidenceImport,
    wanted: set[str],
    saved: bool,
    idempotency_key: str,
) -> None:
    """Keep the answer under ``idempotency_key`` with the newest adds, as Save
    keeps its own. Read again first: Save may have written the payload since."""
    locked = HostedHarnessJob.no_workspace_objects.select_for_update().get(
        id=environment_id
    )
    payload = dict(locked.payload or {})
    metadata = dict(payload.get("metadata") or {})
    adds = {
        key: entry
        for key, entry in (metadata.get(EVIDENCE_ADDS) or {}).items()
        if isinstance(entry, dict)
    }
    adds[idempotency_key] = {
        "import": str(evidence_import.id),
        "cases": sorted(wanted),
        "saved": saved,
        "at": timezone.now().isoformat(),
    }
    newest = sorted(adds.items(), key=lambda item: str(item[1].get("at") or ""))
    metadata[EVIDENCE_ADDS] = dict(newest[-drafts.DRAFT_SAVES_KEPT :])
    payload["metadata"] = metadata
    locked.payload = payload
    locked.save(update_fields=["payload", "updated_at"])


_SOURCE_KEYWORDS: dict[str, str] = {
    EvidenceImport.SourceKind.SESSION: "from:observe",
    EvidenceImport.SourceKind.CALL: "from:observe",
    EvidenceImport.SourceKind.TRACE: "from:observe",
    EvidenceImport.SourceKind.ERROR_FEED: "from:issue",
    EvidenceImport.SourceKind.FAILING_CASE: "from:failing",
    EvidenceImport.SourceKind.DATASET: "from:dataset",
    EvidenceImport.SourceKind.TRANSCRIPT: "from:transcript",
}


def _with_cases(
    environment: HostedHarnessJob,
    environment_version,
    cases: list[EvidenceImportCase],
    *,
    source_kind: str = "",
    from_issue: bool = False,
    prefetched_cases: Mapping[str, Mapping[str, bytes]] | None = None,
) -> tuple[bytes, set[str]]:
    """The authoring archive with the cases added, and the pieces it changes.
    Stamps a filterable ``from:<source>`` keyword on each added scenario.
    ``from_issue``: the import is an Error Feed issue's, reviewed on its epoch."""
    suite = dict(
        drafts.piece_files(
            environment,
            "suite",
            drafts.fresh_draft(environment, "suite") or environment.suite_version,
        )
    )
    documents = suite_documents(suite)
    source_keyword = "from:issue" if from_issue else _SOURCE_KEYWORDS.get(source_kind)
    for case in cases:
        prefetched = (
            prefetched_cases.get(case.proposal_object_key)
            if prefetched_cases is not None
            else None
        )
        files = (
            dict(prefetched)
            if prefetched is not None
            else archives.read_archive(archives.get_archive(case.proposal_object_key))
        )
        scenario_path = f"scenarios/{case.scenario_key}/scenario.json"
        document = json.loads(files[scenario_path])
        if source_keyword:
            existing_kw = list(document.get("keywords") or [])
            if source_keyword not in existing_kw:
                existing_kw.append(source_keyword)
            document["keywords"] = existing_kw
            files[scenario_path] = json.dumps(document, indent=2).encode()
        suite.update(files)
        documents.append(
            {
                **document,
                "scenario_key": case.scenario_key,
                "folder": f"scenarios/{case.scenario_key}",
            }
        )
    suite["scenarios.json"] = json.dumps(documents, indent=2).encode()
    environment_files = dict(
        drafts.piece_files(environment, "environment", environment_version)
    )
    pieces = {"suite"}
    if any(case.new_sub_goals for case in cases):
        catalogue = json.loads(environment_files[CATALOGUE])
        existing = catalogue.get("sub_goals") or []
        if added := _new_checks(cases, existing, from_issue=from_issue):
            catalogue["sub_goals"] = [*existing, *added]
            environment_files[CATALOGUE] = json.dumps(catalogue, indent=2).encode()
            pieces.add("environment")
    return archives.pack_archive(archives.compose(environment_files, suite)), pieces


def _new_checks(
    cases: list[EvidenceImportCase], existing: list[dict], *, from_issue: bool = False
) -> list[dict]:
    """Keep a proposed name once, but only if every definition agrees. The refusal
    says where to drop the import: an issue's import is not in Draft imports but
    in its epoch's review."""
    by_name: dict[str | None, list[dict]] = defaultdict(list)
    for check in existing:
        by_name[check.get("name")].append(check)
    added = []
    for case in cases:
        for check in case.new_sub_goals or []:
            definitions = by_name[check.get("name")]
            if not definitions:
                definitions.append(check)
                added.append(check)
            elif any(other != check for other in definitions):
                if from_issue:
                    which = f"Scenario {case.position + 1}"
                    then = "Discard this review, then run Epoch from the issue again."
                else:
                    which = f"Case {case.position + 1}"
                    then = (
                        "Discard this import from Draft imports, then re-import its "
                        "sources and draft again."
                    )
                raise HostedHarnessError(
                    "evidence_check_conflict",
                    f"{which} defines a check differently from another check with "
                    f"the same name. {then}",
                    status_code=409,
                )
    return added


def _label(
    environment: HostedHarnessJob, evidence_import: EvidenceImport, keys: list[str]
) -> None:
    """Give the scenarios just added the import's suite and tags, replacing what
    an earlier add gave the same keys. Nothing when the import names neither."""
    if not evidence_import.suite and not evidence_import.tags:
        return
    HarnessScenarioLabel.objects.bulk_create(
        [
            HarnessScenarioLabel(
                organization_id=environment.organization_id,
                workspace_id=environment.workspace_id,
                environment=environment,
                scenario_key=key,
                suite=evidence_import.suite,
                tags=list(evidence_import.tags or []),
            )
            for key in keys
        ],
        update_conflicts=True,
        unique_fields=["environment", "scenario_key"],
        update_fields=["suite", "tags", "updated_at"],
    )


def _locked_cases(
    evidence_import: EvidenceImport, case_ids: list[str], statuses
) -> list[EvidenceImportCase]:
    """With the environment already locked, lock the requested cases until commit.
    Refused unless every one belongs to the import and is in ``statuses``."""
    cases = list(
        EvidenceImportCase.objects.select_for_update()
        .filter(evidence_import=evidence_import, id__in=case_ids, status__in=statuses)
        .order_by("position", "variant")
    )
    if len(cases) != len(set(case_ids)):
        raise HostedHarnessError(
            "evidence_case_not_reviewable",
            "Only this import's drafted cases can be changed here; some have "
            "changed since. Look again.",
            status_code=409,
        )
    return cases


_PROMOTED_ON_REJECT = "promoted_on_reject_case_ids"
# An import's own repeats a Reject relinked to another import's copy.
_RELINKED_ON_REJECT = "relinked_on_reject_case_ids"
# Private import bookkeeping beside the original selection, never environment metadata.
_REJECT_PROMOTIONS = "reject_promotions"


def _promotion_revision(case: EvidenceImportCase) -> str:
    """Hash all concrete fields (including updated_at) to detect any mutation."""
    values = {f.attname: f.value_from_object(case) for f in case._meta.concrete_fields}
    snapshot = json.dumps(values, sort_keys=True, default=str)
    return hashlib.sha256(snapshot.encode()).hexdigest()


def _relinked_on_reject(evidence_import: EvidenceImport) -> set[str]:
    return set((evidence_import.selection or {}).get(_RELINKED_ON_REJECT, []))


def _replaced_on_reject(evidence_import: EvidenceImport) -> set[str]:
    # The request may have read this import before another Reject took the lock.
    # Read it from the primary, where the lock and the record's writes are.
    evidence_import.refresh_from_db(using="default", fields=["selection"])
    return set((evidence_import.selection or {}).get(_PROMOTED_ON_REJECT, []))


def _reject_promotion_error(
    message: str = (
        "A copy of this case is now the one to draft, so this rejection "
        "can't be undone."
    ),
) -> HostedHarnessError:
    return HostedHarnessError("case_copy_promoted", message, status_code=409)


def _locked_promotion(
    evidence_import: EvidenceImport, copy_id: str, revision: str
) -> EvidenceImportCase:
    # Starting a draft locks the copy's import before reading pending cases.
    # Take it in the same order so it cannot queue a demoted copy.
    owner = (
        EvidenceImport.no_workspace_objects.select_for_update(of=("self",))
        .filter(environment_id=evidence_import.environment_id, cases__id=copy_id)
        .only("id")
        .first()
    )
    copy_case = (
        owner.cases.select_for_update()
        .filter(
            pk=copy_id,
            status=EvidenceImportCase.Status.PENDING,
            duplicate_of=None,
        )
        .first()
        if owner is not None
        else None
    )
    if (
        not isinstance(copy_case, EvidenceImportCase)
        or _promotion_revision(copy_case) != revision
    ):
        raise _reject_promotion_error()
    return copy_case


def _undo_reject_promotions(
    owner: EvidenceImport,
    cases: list[EvidenceImportCase],
    *,
    reads: RepeatReads,
) -> None:
    selection = copy.deepcopy(owner.selection or {})
    records: dict[str, dict[str, Any]] = selection.get(_REJECT_PROMOTIONS, {})
    legacy_promoted = set(selection.get(_PROMOTED_ON_REJECT, []))
    own_relinked_all = set(selection.get(_RELINKED_ON_REJECT, []))

    case_id_strs = {str(c.id) for c in cases}
    if (legacy_promoted - set(records)) & case_id_strs:
        raise _reject_promotion_error()

    restoring: dict[EvidenceImportCase, dict[str, Any]] = {
        case: records.pop(str(case.id)) for case in cases if str(case.id) in records
    }
    if not restoring:
        return

    # 1. Validate & lock every promoted copy before mutating any row.
    promoted: dict[EvidenceImportCase, EvidenceImportCase] = {}
    for original, record in restoring.items():
        if "promoted" in record:
            copy_id, revision = record["promoted"]
            promoted[original] = _locked_promotion(owner, copy_id, revision)

    # 2. Validate & lock every recorded relinked repeat before mutating any row.
    # A recorded link that moved on or disappeared must refuse (409), never silently skip.
    locked_relinks: list[tuple[EvidenceImportCase, list[EvidenceImportCase]]] = []
    for original, record in restoring.items():
        for target_id, repeat_ids in record.get("relinked", {}).items():
            wanted = sorted(set(repeat_ids))
            if not wanted:
                continue
            found = list(
                EvidenceImportCase.objects.select_for_update(of=("self",))
                .filter(
                    pk__in=wanted,
                    evidence_import__environment_id=owner.environment_id,
                    evidence_import__deleted=False,
                    status=EvidenceImportCase.Status.DUPLICATE,
                    duplicate_of_id=target_id,
                )
                .order_by("id")
            )
            if len(found) != len(wanted):
                raise _reject_promotion_error()
            locked_relinks.append((original, found))

    # 3. Refuse if any other live original holds this evidence (including a
    # competing original imported after a source edit, or an unreadable holder
    # when Observe is unavailable — fail-closed, never treated as stale).
    sources = [case for case in cases if case.variant == 0]
    held = _held(
        owner,
        sources,
        _REPEATED_STATUSES,
        leaving=[copy_case.id for copy_case in promoted.values()],
        reads=reads,
        fail_closed_unreadable=True,
    )
    if any(held.of(owner, case) for case in sources):
        raise _reject_promotion_error()

    # 4. All checks passed under lock — apply restorations atomically.
    now = timezone.now()
    for original, repeat_rows in locked_relinks:
        for row in repeat_rows:
            row.duplicate_of = original
            row.updated_at = now
        EvidenceImportCase.objects.bulk_update(
            repeat_rows, ["duplicate_of", "updated_at"]
        )

    repeats = EvidenceImportCase.objects.filter(
        evidence_import__environment_id=owner.environment_id,
        evidence_import__deleted=False,
        status=EvidenceImportCase.Status.DUPLICATE,
    )
    demoted: dict[str, str] = {}
    for original, copy_case in promoted.items():
        repeats.filter(duplicate_of=copy_case).update(
            duplicate_of=original, updated_at=now
        )
        copy_case.status = EvidenceImportCase.Status.DUPLICATE
        copy_case.duplicate_of = original
        copy_case.updated_at = now
        copy_case.save(update_fields=["status", "duplicate_of", "updated_at"])
        demoted[str(copy_case.id)] = str(original.id)

    for original, record in restoring.items():
        legacy_promoted.discard(str(original.id))
        for own_id in record.get("own_relinked", []):
            own_relinked_all.discard(own_id)

    # Partial batch Undo: rewrite remaining records whose relinked target was
    # just demoted so a later separate Undo still finds those repeats there.
    if demoted and records:
        for record in records.values():
            links = record.get("relinked", {})
            for target_id in list(links.keys() & demoted.keys()):
                links.setdefault(demoted[target_id], []).extend(links.pop(target_id))

    if records:
        selection[_REJECT_PROMOTIONS] = records
    else:
        selection.pop(_REJECT_PROMOTIONS, None)
    if legacy_promoted:
        selection[_PROMOTED_ON_REJECT] = sorted(legacy_promoted)
    else:
        selection.pop(_PROMOTED_ON_REJECT, None)
    if own_relinked_all:
        selection[_RELINKED_ON_REJECT] = sorted(own_relinked_all)
    else:
        selection.pop(_RELINKED_ON_REJECT, None)

    owner.selection = selection or None
    owner.save(update_fields=["selection", "updated_at"])


def reject_cases(
    evidence_import: EvidenceImport,
    case_ids: list[str],
    *,
    reason: str,
    promotion_reads: RepeatReads | None = None,
) -> None:
    """A person rejects drafted or blocked cases, keeping their reason on each.
    Preserves ``reason_code`` for blocked cases so Undo restores them losslessly.
    A rejected case holds its source back from no later import."""
    reads = (
        promotion_reads
        if promotion_reads is not None
        else read_promotion_candidates(evidence_import, case_ids=case_ids)
    )
    with transaction.atomic():
        lock_import_environment(evidence_import.environment_id)
        cases = _locked_cases(
            evidence_import,
            case_ids,
            (EvidenceImportCase.Status.DRAFTED, EvidenceImportCase.Status.BLOCKED),
        )
        rejected = [case.id for case in cases]
        undo_records: dict[str, dict[str, Any]] = {}
        # As a discard does: "Already imported" never points at a rejected case.
        replaced = _promote_duplicates(
            evidence_import,
            rejected,
            reads=reads,
            relink_own_repeats=True,
            undo_records=undo_records,
        )
        if replaced or undo_records:
            previous = _replaced_on_reject(evidence_import)
            selection = copy.deepcopy(evidence_import.selection or {})
            if replaced:
                selection[_PROMOTED_ON_REJECT] = sorted(previous | replaced)
            if undo_records:
                existing_records = selection.get(_REJECT_PROMOTIONS, {})
                existing_records.update(undo_records)
                selection[_REJECT_PROMOTIONS] = existing_records
            evidence_import.selection = selection
            evidence_import.save(update_fields=["selection", "updated_at"])
        now = timezone.now()
        for case in cases:
            if case.status == EvidenceImportCase.Status.DRAFTED:
                case.reason_code = ""
            case.status = EvidenceImportCase.Status.REJECTED
            case.reason = reason
            case.updated_at = now
        EvidenceImportCase.objects.bulk_update(
            cases, ["status", "reason", "reason_code", "updated_at"]
        )
        _clear_pending_reproduction(rejected, now)


def unreject_cases(
    evidence_import: EvidenceImport,
    case_ids: list[str],
    *,
    repeat_reads: RepeatReads | None = None,
) -> None:
    """Restore previously rejected cases to drafted (when a draft proposal
    exists) or blocked (otherwise), demoting any copy promoted by the rejection
    and restoring relinked repeats when nothing has moved on."""
    reads = repeat_reads
    if reads is None:
        rejected_preview = list(
            EvidenceImportCase.objects.filter(
                evidence_import=evidence_import,
                id__in=case_ids,
                status=EvidenceImportCase.Status.REJECTED,
            )
        )
        sources_preview = [case for case in rejected_preview if case.variant == 0]
        reads = read_repeat_candidates(
            evidence_import.environment_id,
            keys=[
                key
                for case in sources_preview
                if (key := _source_key(evidence_import, case.source_id, case=case))
            ],
            digests=[
                case.content_digest for case in sources_preview if case.content_digest
            ],
        )
    with transaction.atomic():
        lock_import_environment(evidence_import.environment_id)
        owner = (
            EvidenceImport.no_workspace_objects.select_for_update()
            .filter(
                pk=evidence_import.pk,
                environment_id=evidence_import.environment_id,
            )
            .first()
        )
        if owner is None:
            raise HostedHarnessError(
                "evidence_case_not_reviewable",
                "Only this import's drafted cases can be changed here; some have "
                "changed since. Look again.",
                status_code=409,
            )
        cases = _locked_cases(
            owner,
            case_ids,
            (EvidenceImportCase.Status.REJECTED,),
        )
        _undo_reject_promotions(owner, cases, reads=reads)
        now = timezone.now()
        for case in cases:
            if case.proposal_object_key and case.scenario_key:
                case.status = EvidenceImportCase.Status.DRAFTED
                case.reason = ""
                case.reason_code = ""
            else:
                case.status = EvidenceImportCase.Status.BLOCKED
                case.reason = ""
            case.updated_at = now
        EvidenceImportCase.objects.bulk_update(
            cases, ["status", "reason", "reason_code", "updated_at"]
        )


def merge_cases(
    evidence_import: EvidenceImport, case_ids: list[str], *, keep: str
) -> None:
    """A person says drafted cases are the same situation: ``keep`` stays, and
    the others are merged into it, so adding it records their sources too."""
    with transaction.atomic():
        lock_import_environment(evidence_import.environment_id)
        cases = _locked_cases(
            evidence_import, case_ids, (EvidenceImportCase.Status.DRAFTED,)
        )
        merged = [case.id for case in cases if str(case.id) != keep]
        now = timezone.now()
        # A repeat of a merged case repeats the kept one, and counts as one more
        # source of it once it is added.
        EvidenceImportCase.objects.filter(duplicate_of_id__in=merged).update(
            duplicate_of_id=keep, updated_at=now
        )
        EvidenceImportCase.objects.filter(id__in=merged).update(
            status=EvidenceImportCase.Status.MERGED,
            merged_into_id=keep,
            updated_at=now,
        )
        _clear_pending_reproduction(merged, now)
