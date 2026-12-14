"""Reads for "From an Error Feed issue" in the Add scenarios drawer.

Lists open Error Feed issues on the environment's agent's linked Observe project
and expands any issue into distinct failing situations from its stored
``TraceGroupingIssueState.prototype_occurrence_ids`` (0 LLM calls on open),
falling back to ``issue_sample`` for eval/legacy issues with no prototypes.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from django.db.models import CharField, Count, Q
from django.db.models.functions import Cast

from model_hub.models.develop_dataset import Dataset, Row
from simulate.models import (
    AgentDefinition,
    EvidenceImport,
    EvidenceImportCase,
    HostedHarnessJob,
)
from simulate.selectors.agent_fix_issue import (
    _uuids,
    issue_sample,
    member_units,
    requested_issue,
)
from simulate.selectors.evidence_import import MAX_IMPORTED_ROWS
from simulate.services.agent_overview import observe_project
from simulate.services.agent_setup import agent_summary
from simulate.services.evidence_import import _gone_from_suite, _stale_drafts
from tracer.models.project import Project
from tracer.models.trace_error_analysis import FeedIssueStatus
from tracer.models.trace_grouping import TraceGroupingIssueState
from tracer.models.trace_investigation import TraceInvestigationFinding
from tracer.queries.feed import (
    _apply_filters,
    _base_qs,
    _current_memberships,
    _user_and_session_counts,
    priority_to_severity,
    voice_project_ids,
)

MAX_PROTOTYPES = 5
_OPEN_REVIEW_STATUSES = (
    EvidenceImportCase.Status.PENDING,
    EvidenceImportCase.Status.QUEUED,
    EvidenceImportCase.Status.DRAFTED,
)


@dataclass(frozen=True)
class AgentProjectLink:
    agent: AgentDefinition | None
    project: Project | None
    agent_kind: str | None


def agent_observe_project(environment: HostedHarnessJob) -> AgentProjectLink:
    """The environment's agent and its linked production Observe project, if any."""
    run_test = getattr(environment, "run_test", None)
    agent_id = getattr(run_test, "agent_definition_id", None) if run_test else None
    if agent_id is None:
        return AgentProjectLink(agent=None, project=None, agent_kind=None)
    agent = (
        AgentDefinition.no_workspace_objects.filter(id=agent_id, deleted=False)
        .select_related("production_project", "observability_provider__project")
        .first()
    )
    if agent is None:
        return AgentProjectLink(agent=None, project=None, agent_kind=None)
    kind = agent_summary(agent.id).kind
    ref = observe_project(agent, kind)
    if ref is None:
        return AgentProjectLink(agent=agent, project=None, agent_kind=kind)
    project = Project.no_workspace_objects.filter(id=ref["id"], deleted=False).first()
    return AgentProjectLink(agent=agent, project=project, agent_kind=kind)


def _issue_import_counts(
    environment: HostedHarnessJob, issue_ids: list[UUID]
) -> dict[UUID, dict[str, int]]:
    """Per-issue already-added, awaiting-review, and reproduced scenario counts
    for ``environment``, in one query."""
    if not issue_ids:
        return {}
    cases = (
        EvidenceImportCase.no_workspace_objects.filter(
            Q(source_issue_id__in=issue_ids)
            | Q(evidence_import__source_issue_id__in=issue_ids),
            evidence_import__environment=environment,
            evidence_import__deleted=False,
            duplicate_of__isnull=True,
            variant=0,
        )
        .exclude(_stale_drafts(environment))
        .exclude(_gone_from_suite(environment))
        .values(
            "source_issue_id",
            "evidence_import__source_issue_id",
            "source_id",
            "status",
            "reproduction",
        )
    )
    # Deduplicate per (issue_id, source_id) with ADDED winning over open-review
    # DRAFTED (matching _imported_source_states), so one situation is never
    # counted as both added and drafted.
    per_source: dict[UUID, dict[str, tuple[str, bool]]] = defaultdict(dict)
    for row in cases:
        issue_id = row["source_issue_id"] or row["evidence_import__source_issue_id"]
        source_id = str(row["source_id"] or "")
        repro = row.get("reproduction")
        reproduced = isinstance(repro, dict) and repro.get("status") == "reproduced"
        if row["status"] == EvidenceImportCase.Status.ADDED:
            state = "added"
        elif row["status"] in _OPEN_REVIEW_STATUSES:
            state = "drafted"
        else:
            continue
        prev = per_source[issue_id].get(source_id)
        if prev is None:
            per_source[issue_id][source_id] = (state, reproduced)
        else:
            prev_state, prev_repro = prev
            next_state = (
                "added" if (prev_state == "added" or state == "added") else "drafted"
            )
            per_source[issue_id][source_id] = (next_state, prev_repro or reproduced)

    counts: dict[UUID, dict[str, int]] = defaultdict(
        lambda: {"added_count": 0, "drafted_count": 0, "reproduced_count": 0}
    )
    for issue_id, source_map in per_source.items():
        bucket = counts[issue_id]
        for state, reproduced in source_map.values():
            if state == "added":
                bucket["added_count"] += 1
            elif state == "drafted":
                bucket["drafted_count"] += 1
            if reproduced:
                bucket["reproduced_count"] += 1
    return counts


def error_feed_issues(
    environment: HostedHarnessJob,
    *,
    project: Project,
    search: str | None = None,
    severity: str | None = None,
    status: str = "open",
    limit: int = 25,
    offset: int = 0,
) -> dict[str, Any]:
    """Paginated Error Feed issues on ``project`` enriched with how many
    scenarios ``environment`` already added or drafted from each issue."""
    pid = str(project.id)
    qs = _base_qs([pid])
    qs = _apply_filters(
        qs,
        search=search or None,
        severity=severity or None,
    )
    wanted = status or "open"
    if wanted == "open":
        qs = qs.exclude(status=FeedIssueStatus.RESOLVED)
    elif wanted != "all":
        qs = qs.filter(status=wanted)
    qs = qs.order_by("-last_seen")

    total = qs.count()
    clusters = list(qs[offset : offset + limit])
    cluster_pks = [c.id for c in clusters]
    cluster_pk_strs = [str(c.id) for c in clusters]
    _, sessions_map = (
        _user_and_session_counts(cluster_pk_strs) if cluster_pk_strs else ({}, {})
    )
    modality = "voice" if pid in voice_project_ids([pid]) else "text"
    counts = _issue_import_counts(environment, cluster_pks)
    prototype_counts = {
        cluster_id: min(len(_uuids(proto_ids or [])), MAX_PROTOTYPES)
        for cluster_id, proto_ids in TraceGroupingIssueState.objects.filter(
            cluster_id__in=cluster_pks
        ).values_list("cluster_id", "prototype_occurrence_ids")
    }
    items = []
    for cluster in clusters:
        tally = counts.get(cluster.id, {})
        items.append(
            {
                "id": str(cluster.id),
                "cluster_id": cluster.cluster_id,
                "project_id": pid,
                "title": cluster.title or cluster.issue_category or cluster.cluster_id,
                "description": cluster.combined_description or "",
                "severity": priority_to_severity(cluster.priority),
                "status": cluster.status,
                "error_count": cluster.error_count or 0,
                "unique_traces": cluster.unique_traces or 0,
                "sessions": sessions_map.get(str(cluster.id), 0),
                "first_seen": cluster.first_seen,
                "last_seen": cluster.last_seen,
                "modality": modality,
                "situations_count": prototype_counts.get(cluster.id, 0),
                "added_count": tally.get("added_count", 0),
                "drafted_count": tally.get("drafted_count", 0),
                "reproduced_count": tally.get("reproduced_count", 0),
            }
        )
    return {
        "project": {"id": pid, "name": project.name},
        "total": total,
        "limit": limit,
        "offset": offset,
        "items": items,
    }


def _imported_source_states(
    environment: HostedHarnessJob, project: Project, source_ids: list[str]
) -> dict[str, str]:
    """Map each ``source_id`` already added or awaiting review in ``environment``
    to ``'added'`` or ``'drafted'``."""
    if not source_ids:
        return {}
    rows = (
        EvidenceImportCase.no_workspace_objects.filter(
            evidence_import__environment=environment,
            evidence_import__deleted=False,
            evidence_import__project=project,
            source_id__in=source_ids,
            status__in=(
                EvidenceImportCase.Status.ADDED,
                *_OPEN_REVIEW_STATUSES,
            ),
            duplicate_of__isnull=True,
            variant=0,
        )
        .exclude(_stale_drafts(environment))
        .exclude(_gone_from_suite(environment))
        .values_list("source_id", "status")
    )
    states: dict[str, str] = {}
    for sid, st in rows:
        if st == EvidenceImportCase.Status.ADDED:
            states[sid] = "added"
        elif states.get(sid) != "added":
            states[sid] = "drafted"
    return states


def issue_situations(
    environment: HostedHarnessJob,
    project: Project,
    cluster_id: str,
) -> dict[str, Any] | None:
    """Expand one Error Feed issue into up to 5 distinct failing situations
    (0 LLM calls), backed by ``TraceGroupingIssueState.prototype_occurrence_ids``
    and falling back to ``issue_sample`` for eval/legacy clusters."""
    issue = requested_issue(cluster_id, project)
    if issue is None:
        return None
    state = TraceGroupingIssueState.objects.filter(cluster=issue).first()
    prototypes = _uuids(state.prototype_occurrence_ids if state else [])[
        :MAX_PROTOTYPES
    ]

    raw_items: list[dict[str, Any]] = []
    if prototypes and issue.eval_target_type != "session":
        members = _current_memberships().filter(cluster=issue)
        finding_traces = {
            str(fid): str(tid)
            for fid, tid in members.filter(finding_id__in=prototypes).values_list(
                "finding_id", "trace_id"
            )
            if tid is not None
        }
        statements = {
            str(fid): (stmt or "").strip()
            for fid, stmt in TraceInvestigationFinding.objects.filter(
                id__in=prototypes
            ).values_list("id", "statement")
        }
        trace_ids = [finding_traces[p] for p in prototypes if p in finding_traces]
        units = member_units(issue, trace_ids) if trace_ids else {}
        seen_sources: set[str] = set()
        for proto_id in prototypes:
            trace_id = finding_traces.get(proto_id)
            if not trace_id or trace_id not in units:
                continue
            unit, source_id, started_at = units[trace_id]
            if source_id in seen_sources:
                continue
            seen_sources.add(source_id)
            summary = statements.get(proto_id) or issue.title or "Failing trace"
            raw_items.append(
                {
                    "id": proto_id,
                    "source_id": source_id,
                    "unit": unit,
                    "trace_id": trace_id,
                    "summary": summary[:280],
                    "reason": "prototype",
                    "started_at": started_at,
                }
            )

    if not raw_items:
        sample = issue_sample(issue, None, picks=MAX_PROTOTYPES, alternates=0)
        for pick in sample.picks:
            raw_items.append(
                {
                    "id": pick.member_id,
                    "source_id": pick.source_id,
                    "unit": pick.unit,
                    "trace_id": pick.member_id,
                    "summary": issue.title or "Failing trace",
                    "reason": pick.reason,
                    "started_at": pick.started_at,
                }
            )

    source_states = _imported_source_states(
        environment, project, [item["source_id"] for item in raw_items]
    )
    situations = [
        {
            **item,
            "already_added": source_states.get(item["source_id"]) == "added",
            "already_drafted": source_states.get(item["source_id"]) == "drafted",
        }
        for item in raw_items
    ]
    return {
        "issue_id": str(issue.id),
        "cluster_id": issue.cluster_id,
        "title": issue.title,
        "description": issue.combined_description or "",
        "severity": issue.priority or "medium",
        "error_count": issue.error_count,
        "unique_traces": issue.unique_traces,
        "situations": situations,
    }


def imported_observe_sources(
    environment: HostedHarnessJob,
    project: Project,
    source_ids: list[str],
) -> dict[str, str]:
    """Status map (``added`` | ``drafted``) for Observe picker badges."""
    return _imported_source_states(environment, project, source_ids)


def imported_dataset_rows(
    environment: HostedHarnessJob, dataset: Dataset
) -> dict[str, Any]:
    """Map row ids to ``added`` or ``drafted`` for the dataset picker.

    As in the Observe picker, badges follow source identity, not content.
    We use the dataset and row id (``_same_source``) without rereading cells.
    A row stays listed after its cells are edited, even though a later import
    may accept the edited row as new.

    Only rows the dataset still has are listed: a row deleted since it was
    imported is not held, so it neither lowers the picker's whole-dataset count
    nor uses up the left-out budget.

    Return at most ``MAX_IMPORTED_ROWS`` ids in id order, with ``truncated``
    set when more rows were left out.
    """
    limit = MAX_IMPORTED_ROWS
    added = EvidenceImportCase.Status.ADDED
    live_rows = (
        Row.no_workspace_objects.filter(dataset=dataset, deleted=False)
        .annotate(row_id=Cast("id", CharField()))
        .values("row_id")
    )
    # One entry per row: a row added in one import and drafted in another reads
    # as added, as _imported_source_states reads an Observe source.
    rows = (
        EvidenceImportCase.no_workspace_objects.filter(
            evidence_import__environment=environment,
            evidence_import__deleted=False,
            evidence_import__source_kind=EvidenceImport.SourceKind.DATASET,
            evidence_import__dataset=dataset,
            status__in=(added, *_OPEN_REVIEW_STATUSES),
            duplicate_of__isnull=True,
            variant=0,
            source_id__in=live_rows,
        )
        .exclude(_stale_drafts(environment))
        .exclude(_gone_from_suite(environment))
        .values("source_id")
        .annotate(adds=Count("pk", filter=Q(status=added)))
        .order_by("source_id")
    )
    found = list(rows[: limit + 1])
    return {
        "statuses": {
            str(row["source_id"]): "added" if row["adds"] else "drafted"
            for row in found[:limit]
        },
        "truncated": len(found) > limit,
        "limit": limit,
    }
