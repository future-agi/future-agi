"""Reads for an import's two-pane review: the light read it polls while drafting
runs, one case with its source and its draft, and an Observe source at a glance.

The light read comes from the database only: no source is read and nothing is
redacted, so it stays cheap at an import's largest.
"""

from __future__ import annotations

import json
import math
import re
from collections import Counter, defaultdict
from typing import Any
from uuid import UUID

import structlog
from django.db.models import Q
from django.db.models.fields.json import KeyTextTransform

from simulate.models import (
    AgentDefinition,
    AgentFixIssueJob,
    EvidenceImport,
    EvidenceImportCase,
    HostedHarnessConversationMessage,
    HostedHarnessJob,
)
from simulate.pydantic_schemas.agent_fix_issue import IssueJobPhase
from simulate.selectors.evidence_import import (
    DRAFT_BATCH,
    SessionTraces,
    _analysed,
    _analysed_sources,
    _case,
    _provenance,
    _redact_case_bundle,
    _row_name,
    _stored,
    _texts,
    current_evidence,
    is_dataset,
    call_simulated_map,
    is_production,
    is_simulated,
    is_transcript,
    readable_import_cases,
    redacted_texts,
)
from simulate.services.harness_scenarios import call_actor_entries
from simulate.services.harness_versioning import archives, drafts
from simulate.services.hosted_harness import HostedHarnessError
from tracer.models.project import Project
from tracer.models.trace_error_analysis import TraceErrorGroup
from tracer.selectors.observe_evidence import SourceKind, observe_evidence
from tracer.utils.pii_scrubber import REDACTION_TOKENS

logger = structlog.get_logger(__name__)

# The turns a peek shows; the rest are counted.
PEEK_TURNS = 6
CATALOGUE = "sub_goals.json"
CONTRACT = "contract.json"
# Redaction's entity names, as the review groups them.
ENTITY_GROUPS = {
    "PERSON": "names",
    "PHONE_NUMBER": "phone_numbers",
    "EMAIL_ADDRESS": "emails",
    "LOCATION": "addresses",
    "ADDRESS": "addresses",
    "CREDIT_CARD": "account_numbers",
    "IBAN_CODE": "account_numbers",
    "US_BANK_NUMBER": "account_numbers",
    "US_SSN": "account_numbers",
}
_REDACTION_TOKEN_RE = re.compile(
    "|".join(
        re.escape(token) for token in sorted(REDACTION_TOKENS, key=len, reverse=True)
    )
)
# What the drafting view says once drafting stopped, by why it stopped.
STOPPED_MESSAGES: dict[str, str] = {
    EvidenceImport.StopReason.USER: "You stopped drafting.",
    EvidenceImport.StopReason.USAGE_LIMIT: (
        "Drafting stopped: your organization has reached its usage limit. Raise"
        " the limit, then draft again."
    ),
    "prod_disabled": (
        "Drafting stopped: scenarios from production are turned off in this workspace."
    ),
}
_PHASE_STATE = {
    IssueJobPhase.MEASURING: "measuring",
    IssueJobPhase.LAUNCHED: "launched",
    IssueJobPhase.ENDED: "ended",
}


def review_import(environment: HostedHarnessJob, import_id) -> EvidenceImport | None:
    """The import without its cases: the review reads them on its own terms."""
    return (
        EvidenceImport.no_workspace_objects.filter(
            environment=environment, id=import_id, deleted=False
        )
        .select_related("project", "dataset")
        .first()
    )


def in_flight_case_ids(evidence_import: EvidenceImport) -> set[str]:
    """The cases of the batch the builder drafts now: its drafting command's."""
    if evidence_import.drafting_job_id is None:
        return set()
    payload = (
        HostedHarnessConversationMessage._base_manager.filter(
            conversation__job_id=evidence_import.drafting_job_id,
            role=HostedHarnessConversationMessage.Role.USER,
            payload___origin="evidence",
        )
        .order_by("sequence")
        .values_list("payload", flat=True)
        .first()
    )
    return {str(one) for one in (payload or {}).get("_case_ids") or []}


def _source_issue_map(issue_ids: set[UUID]) -> dict[UUID, dict[str, Any]]:
    if not issue_ids:
        return {}
    return {
        row["id"]: {
            "cluster_id": row["cluster_id"],
            "project_id": row["project_id"],
            "title": row["title"],
        }
        for row in TraceErrorGroup.all_objects.filter(id__in=issue_ids).values(
            "id", "cluster_id", "project_id", "title"
        )
    }


def import_review(
    evidence_import: EvidenceImport,
    *,
    epoch_blocker: HostedHarnessError | None,
    readable: frozenset[str] | None = None,
    traces: SessionTraces | None = None,
) -> dict[str, Any]:
    """The import as the review and the drafting progress show it.
    ``epoch_blocker`` is why Run Epoch cannot start now, the caller's to judge.
    ``readable``: for a coding agent, the environment's cases it may read, as
    import_bundle: a case added as a scenario it cannot read is left out of the cases
    and every count, with every case holding the same evidence
    (readable_import_cases). ``traces``: what Observe said this request, as
    tied_case_ids."""
    from simulate.selectors.agent_fix_issue import issue_job_phase, launch_defaults

    every = list(
        EvidenceImportCase.no_workspace_objects.filter(evidence_import=evidence_import)
        .defer("transcript", "new_sub_goals", "parts", "draft_notes")
        .order_by("position", "variant")
    )
    cases = readable_import_cases(evidence_import, every, readable, traces=traces)
    left_out = {case.id for case in every} - {case.id for case in cases}
    source_issues = _source_issue_map(
        {c.source_issue_id for c in cases if c.source_issue_id}
    )
    flying = in_flight_case_ids(evidence_import)
    counts = Counter(case.status for case in cases)
    drafting = sum(
        case.status == EvidenceImportCase.Status.QUEUED and str(case.id) in flying
        for case in cases
    )
    queued = counts[EvidenceImportCase.Status.QUEUED] - drafting
    done = evidence_import.drafting_batches_done
    merged: dict[UUID, list[EvidenceImportCase]] = defaultdict(list)
    for case in cases:
        if case.merged_into_id is not None:
            merged[case.merged_into_id].append(case)
    names = _names(evidence_import, cases)
    job = (
        AgentFixIssueJob.no_workspace_objects.filter(evidence_import=evidence_import)
        .select_related("baseline_run", "evidence_import")
        .order_by("-created_at", "-id")
        .first()
    )
    repro_counts: Counter[str] = Counter()
    for case in cases:
        repro = case.reproduction
        if isinstance(repro, dict) and repro.get("status"):
            repro_status = str(repro["status"])
            if (
                repro_status in ("pending", "running")
                and case.status != EvidenceImportCase.Status.DRAFTED
            ):
                continue
            repro_counts[repro_status] += 1
    repro_pending = repro_counts["pending"] + repro_counts["running"]
    repro_done = (
        repro_counts["reproduced"]
        + repro_counts["not_reproduced"]
        + repro_counts["inconclusive"]
        + repro_counts["failed"]
    )
    repro_total = repro_pending + repro_done
    base_simulated = is_simulated(evidence_import)
    sim_by_source = call_simulated_map(evidence_import, cases)
    if (
        evidence_import.source_kind == EvidenceImport.SourceKind.CALL
        and not base_simulated
        and cases
    ):
        review_simulated = all(sim_by_source.get(c.source_id, False) for c in cases)
        review_production = any(
            not sim_by_source.get(c.source_id, False) for c in cases
        )
    else:
        review_simulated = base_simulated
        review_production = is_production(evidence_import)
    return {
        "id": evidence_import.id,
        "source_kind": evidence_import.source_kind,
        "source_name": _source_name(evidence_import, cases),
        "project_id": evidence_import.project_id,
        "dataset_id": evidence_import.dataset_id,
        "created_at": evidence_import.created_at,
        "production": review_production,
        "simulated": review_simulated,
        "drafting": evidence_import.drafting_job_id is not None or queued > 0,
        "reproducing": repro_pending > 0,
        "reproduce_trials": evidence_import.reproduce_trials,
        "reproduce_progress": {
            "total": repro_total,
            "done": repro_done,
            "reproduced": repro_counts["reproduced"],
            "not_reproduced": repro_counts["not_reproduced"],
            "inconclusive": repro_counts["inconclusive"],
            "failed": repro_counts["failed"],
        },
        "goal": evidence_import.goal,
        "starting_data": evidence_import.starting_data,
        "suite": evidence_import.suite,
        "tags": list(evidence_import.tags or []),
        "progress": {
            "total": len(cases),
            "pending": counts[EvidenceImportCase.Status.PENDING],
            "queued": queued,
            "drafting": drafting,
            "drafted": counts[EvidenceImportCase.Status.DRAFTED],
            "blocked": counts[EvidenceImportCase.Status.BLOCKED],
            "rejected": counts[EvidenceImportCase.Status.REJECTED],
            "merged": counts[EvidenceImportCase.Status.MERGED],
            "added": counts[EvidenceImportCase.Status.ADDED],
            "batch_size": DRAFT_BATCH,
            "batches_done": done,
            "batches_total": done + batches(queued + drafting),
            "stopped": evidence_import.drafting_stopped_at is not None,
            "stopped_reason": (stopped := evidence_import.drafting_stopped_reason),
            "stopped_message": STOPPED_MESSAGES.get(stopped, "") if stopped else "",
        },
        "epoch_blocker": (
            {"code": epoch_blocker.code, "message": epoch_blocker.message}
            if epoch_blocker is not None
            else None
        ),
        "epoch_defaults": launch_defaults(evidence_import.environment),
        "epoch": _epoch(job, issue_job_phase(job)) if job is not None else None,
        "cases": [
            {
                "id": case.id,
                "source_id": case.source_id,
                "simulated": sim_by_source.get(case.source_id, base_simulated),
                "source_ref": case.source_ref,
                "source_unit": case.source_unit,
                "source_issue": (
                    source_issues.get(case.source_issue_id)
                    if case.source_issue_id
                    else None
                ),
                "source_run_id": case.source_run_id,
                "source_scenario_key": case.source_scenario_key,
                "reproduction": case.reproduction,
                "name": names.get(case.id, ""),
                "status": case.status,
                "reason_code": case.reason_code,
                "reason": case.reason
                if case.status == EvidenceImportCase.Status.REJECTED
                else "",
                "scenario_name": case.scenario_name,
                "shows": case.shows,
                "variant": case.variant,
                "variant_of": (
                    case.variant_of_id if case.variant_of_id not in left_out else None
                ),
                "merged_into": case.merged_into_id,
                "sources": [
                    {
                        "case_id": one.id,
                        "source_id": one.source_id,
                        "source_ref": one.source_ref,
                    }
                    for one in [case, *merged.get(case.id, [])]
                ],
            }
            for case in cases
        ],
    }


def batches(cases: int) -> int:
    return math.ceil(cases / DRAFT_BATCH)


def _names(
    evidence_import: EvidenceImport, cases: list[EvidenceImportCase]
) -> dict[UUID, str]:
    """What each case is called: a transcript's name, a dataset row's dataset,
    an Error Feed issue tag + short source id, or a failing case's parent key."""
    if is_dataset(evidence_import):
        name = _row_name(evidence_import, cases[0]) if cases else ""
        return {case.id: name for case in cases}
    if evidence_import.source_kind == EvidenceImport.SourceKind.FAILING_CASE:
        return {
            case.id: (
                f"{case.source_scenario_key} · variation {case.variant}"
                if case.variant
                else case.source_scenario_key
            )
            for case in cases
        }
    if evidence_import.source_kind == EvidenceImport.SourceKind.ERROR_FEED:
        return {
            case.id: (
                f"{case.source_ref} · {case.source_id[:8]}"
                if case.source_ref
                else case.source_id[:8]
            )
            for case in cases
        }
    if not is_transcript(evidence_import):
        return {case.id: case.source_id[:8] for case in cases}
    return dict(
        EvidenceImportCase.no_workspace_objects.filter(evidence_import=evidence_import)
        .annotate(given=KeyTextTransform("name", "transcript"))
        .values_list("id", "given")
    )


def _source_name(
    evidence_import: EvidenceImport, cases: list[EvidenceImportCase]
) -> str | None:
    """The import's project or dataset, else the first case the review shows: a
    transcript's name. ``cases`` are in review order."""
    if source := evidence_import.project or evidence_import.dataset:
        return source.name
    if evidence_import.source_kind == EvidenceImport.SourceKind.FAILING_CASE:
        return "Failing cases"
    if not cases:
        return None
    return (
        EvidenceImportCase.no_workspace_objects.filter(id=cases[0].id)
        .annotate(given=KeyTextTransform("name", "transcript"))
        .values_list("given", flat=True)
        .first()
    ) or None


def _epoch(job: AgentFixIssueJob, phase: IssueJobPhase) -> dict[str, Any] | None:
    state = _PHASE_STATE.get(phase)
    if state is None:
        return None
    run = job.baseline_run
    return {
        "state": state,
        "job_id": job.id,
        "baseline_run_id": getattr(run, "test_execution_id", None),
        "baseline_run_test_id": getattr(run, "run_test_id", None),
        "fix_run_id": job.fix_run_id,
        "ending": job.ending or None,
    }


def case_detail(
    environment: HostedHarnessJob,
    evidence_import: EvidenceImport,
    case: EvidenceImportCase,
) -> dict[str, Any]:
    """One case with its source read now, redacted, and the scenario drafted for
    it, beside the environment's checks and tools."""
    transcript = is_transcript(evidence_import)
    evidence = current_evidence(evidence_import, [case]).get(case.source_id)
    also, repeated = _provenance([case])
    bundle = _case(
        # A case not read yet is read here, so its parts are known.
        case if case.parts is not None else _as_read(case),
        evidence,
        evidence_import.source_kind,
        _stored(case) if transcript else None,
        name=_row_name(evidence_import, case) if is_dataset(evidence_import) else "",
        also_from=also.get(case.id, 0),
        duplicate_of=repeated.get(case.duplicate_of_id)
        if case.duplicate_of_id
        else None,
    )
    if evidence is None:
        redaction_counts: list[dict[str, Any]] = []
    elif transcript:
        redaction_counts = _stored_redaction_counts(case, evidence, evidence_import)
    else:
        by_slot, _method, _reason = _analysed_sources(
            [case], {case.source_id: evidence}
        )
        bundle = _redact_case_bundle(bundle, case.source_id, by_slot)
        redaction_counts = _counts_from_findings(hits for _, hits in by_slot.values())
    world = _world(environment) if case.proposal_object_key else {}
    return {
        **bundle.__dict__,
        "source_ref": case.source_ref,
        "source_unit": case.source_unit,
        "source_issue": (
            _source_issue_map({case.source_issue_id}).get(case.source_issue_id)
            if case.source_issue_id
            else None
        ),
        "source_run_id": case.source_run_id,
        "source_scenario_key": case.source_scenario_key,
        "reproduction": case.reproduction,
        "reason_code": case.reason_code,
        "reason": case.reason
        if case.status == EvidenceImportCase.Status.REJECTED
        else "",
        "shows": case.shows,
        "draft": _draft(case, world),
        "notes": case.draft_notes,
        "evidence_class": (
            "conversation"
            if evidence_import.starting_data == EvidenceImport.StartingData.CONVERSATION
            # No source records the starting state yet, so it is never observed.
            else "synthetic"
        ),
        "redaction_counts": redaction_counts,
        "tools": _tools(evidence, world) if evidence else [],
    }


def _as_read(case: EvidenceImportCase) -> EvidenceImportCase:
    case.parts = {}
    return case


def _world(environment: HostedHarnessJob) -> dict[str, Any]:
    """The checks and tools of the environment the drafts were proved on."""
    version = (
        drafts.fresh_draft(environment, "environment")
        or environment.environment_version
    )
    if version is None:
        return {}
    files = drafts.piece_files(environment, "environment", version)
    return {
        "checks": {
            str(one.get("name")): one
            for one in _json(files.get(CATALOGUE)).get("sub_goals") or []
            if isinstance(one, dict)
        },
        "tools": {
            str(one.get("name"))
            for one in _json(files.get(CONTRACT)).get("tools") or []
            if isinstance(one, dict)
        },
    }


def _json(data: bytes | None) -> dict:
    try:
        body = json.loads(data) if data else {}
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


def _draft(case: EvidenceImportCase, world: dict[str, Any]) -> dict[str, Any] | None:
    """The drafted scenario, as its scenario.json holds it; None before drafting."""
    if not case.proposal_object_key:
        return None
    files = archives.read_archive(archives.get_archive(case.proposal_object_key))
    document = _json(files.get(f"scenarios/{case.scenario_key}/scenario.json"))
    new = {str(one.get("name")): one for one in case.new_sub_goals or []}
    checks = world.get("checks") or {}
    sub_goals = []
    for name in document.get("sub_goals") or []:
        entry = new.get(str(name)) or checks.get(str(name)) or {}
        sub_goals.append(
            {
                "name": str(name),
                "what": str(entry.get("what") or entry.get("description") or ""),
                "critical": bool(entry.get("critical", False)),
                "new": str(name) in new,
            }
        )
    return {
        "name": str(document.get("name") or case.scenario_name or ""),
        "instruction": str(document.get("instruction") or ""),
        "tests": str(document.get("tests") or ""),
        "use_case": str(document.get("use_case") or ""),
        "fixture": document.get("fixture"),
        "sub_goals": sub_goals,
        "actors": call_actor_entries(document.get("actors")) or [],
        "door_problem": document.get("door_problem"),
    }


def _stored_redaction_counts(
    case: EvidenceImportCase,
    evidence: Any,
    evidence_import: EvidenceImport,
) -> list[dict[str, Any]]:
    """Personal data categories replaced when a transcript was stored at ingest.

    Stored transcripts already contain ``<TOKEN>`` placeholders, so re-scanning
    them for raw PII finds nothing. Count known redaction tokens in the stored
    case (gated by ``EvidenceImport.redaction.total`` so literal placeholders in
    an unredacted transcript are not misreported), and fall back to the import
    total when a single-case transcript's redacted span was truncated out.
    """
    redaction = evidence_import.redaction
    total = int(redaction.get("total") or 0) if isinstance(redaction, dict) else 0
    if total <= 0:
        return []
    stored = _stored(case)
    texts = [text for *_, text in _texts([case], {case.source_id: evidence})]
    if stored is not None and stored.name:
        texts.append(stored.name)
    counts: Counter[str] = Counter()
    examples: dict[str, str] = {}
    for text in texts:
        for match in _REDACTION_TOKEN_RE.finditer(text or ""):
            token = match.group(0)
            group = ENTITY_GROUPS.get(REDACTION_TOKENS[token], "other")
            counts[group] += 1
            examples.setdefault(group, token)
    if counts:
        return [
            {"entity": group, "count": count, "replacement": examples[group]}
            for group, count in counts.most_common()
        ]
    if evidence_import.cases.count() == 1:
        return [{"entity": "other", "count": total, "replacement": "<REDACTED>"}]
    return []


def _counts_from_findings(found: Any) -> list[dict[str, Any]]:
    """Aggregate entity counts and one example replacement token per group."""
    counts: Counter[str] = Counter()
    examples: dict[str, str] = {}
    for hits in found:
        for hit in hits:
            group = ENTITY_GROUPS.get(hit.entity, "other")
            counts[group] += 1
            examples.setdefault(group, hit.replacement)
    return [
        {"entity": group, "count": count, "replacement": examples[group]}
        for group, count in counts.most_common()
    ]


def _redaction_counts(
    case: EvidenceImportCase,
    evidence: Any,
    *,
    evidence_import: EvidenceImport | None = None,
) -> list[dict[str, Any]]:
    """How many values of each kind redaction replaces in the source, with one
    replacement it puts in; never a value it replaced."""
    resolved_import = evidence_import or case.evidence_import
    if is_transcript(resolved_import):
        return _stored_redaction_counts(case, evidence, resolved_import)
    values = _texts([case], {case.source_id: evidence})
    found, _method, _reason = _analysed([text for *_, text in values])
    return _counts_from_findings(found)


def _tools(evidence, world: dict[str, Any]) -> list[dict[str, Any]]:
    """The tools the source recorded, by name, and whether the world has each."""
    names = redacted_texts(
        list(
            dict.fromkeys(call.name for call in evidence.tool_calls or () if call.name)
        )
    )
    known = world.get("tools") or set()
    return [{"name": name, "in_world": name in known} for name in names]


def peek(project: Project, kind: SourceKind, source_id: str) -> dict[str, Any] | None:
    """One Observe source at a glance: its first turns and its tool calls,
    redacted. None when the project holds no such source."""
    try:
        evidence = observe_evidence(project, kind, [source_id]).get(source_id)
    except Exception as exc:  # noqa: BLE001 - Observe lookup errors map to 503
        logger.warning(
            "evidence_peek_source_unreadable",
            project_id=str(project.id),
            source_kind=str(kind),
            error_type=type(exc).__name__,
        )
        raise HostedHarnessError(
            "evidence_sources_unreadable",
            "Could not read the source from Observe; try again",
            status_code=503,
        ) from exc
    if evidence is None:
        return None
    turns = (evidence.turns or ())[:PEEK_TURNS]
    calls = evidence.tool_calls or ()
    texts = redacted_texts(
        [turn.text or "" for turn in turns] + [call.name or "" for call in calls]
    )
    failed = any(call.failed for call in calls)
    return {
        "turns": [
            {"role": turn.role, "text": text}
            for turn, text in zip(turns, texts[: len(turns)], strict=True)
        ],
        "turns_more": max(
            0, len(evidence.turns or ()) - len(turns) + (evidence.turns_omitted or 0)
        ),
        "tool_calls": [
            {"name": name, "failed": bool(call.failed)}
            for call, name in zip(calls, texts[len(turns) :], strict=True)
        ],
        # Observe never records the starting state.
        "starting_state": "not_recorded",
        "outcome": "failed" if failed else "unknown",
    }


def project_link(project_id) -> Q:
    """Agents whose production traffic is the project: linked to it as a code
    agent's production project, or its project while observability is on."""
    return Q(production_project_id=project_id, production_project__deleted=False) | Q(
        observability_provider__project_id=project_id,
        observability_provider__enabled=True,
        observability_provider__deleted=False,
    )


def linked_agent_ids(project_id) -> list[UUID]:
    return list(
        AgentDefinition.no_workspace_objects.filter(
            project_link(project_id)
        ).values_list("id", flat=True)
    )


def is_agent_project(environment: HostedHarnessJob, project: Project) -> bool:
    """Whether ``project`` is the environment's agent's production traffic."""
    from simulate.selectors.agent_environments import owned_by_any

    return HostedHarnessJob.no_workspace_objects.filter(
        owned_by_any(linked_agent_ids(project.id)), id=environment.id
    ).exists()
