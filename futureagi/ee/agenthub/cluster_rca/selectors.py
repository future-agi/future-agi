"""Read-layer selectors for the cluster-RCA agent (§03 layering).

The agent holds no inline ORM: every database READ goes through a named selector
here. (Its write tools are in-memory only — append a finding / set the synthesis —
so there is no write service.)

Scope classes:
  [explicit]   — takes ``project_id`` and filters on it.
  [transitive] — scoped via ``cluster_uuid`` / ``trace_uuids`` only. ErrorClusterTraces
                 has NO direct project FK, so it stays within one project ONLY
                 when the caller passes a project-validated ``cluster_uuid`` (the
                 agent validates ownership in ``resolve_cluster_context`` /
                 ``__init__``). An unvalidated id reads across projects.
                 EvalLogger has no project FK either, and trace / session ids
                 repeat across projects, so its selectors take a ``scope_q``
                 built by ``eval_rows_for_project_q`` (project-bound).

``select_related`` / ``.only(...)`` are part of each selector's CONTRACT — callers read
related attrs (``i.scan_result.trace_id``, ``er.custom_eval_config.name`` …); dropping
them regresses to N+1 / deferred-field queries. All reads filter ``deleted=False`` and
read FK *columns* (``*_id``), never PG ``Trace`` joins (collector traces have no PG row;
the eval project guard only tests for a PG row with an ``Exists`` subquery).
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from types import SimpleNamespace

from django.db.models import Count, Exists, F, OuterRef, Q
from django.db.models.functions import Coalesce

from ee.agenthub.cluster_rca.types import CountBucket
from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.observation_span import EvalLogger
from tracer.models.project_version import ProjectVersion
from tracer.models.trace import Trace
from tracer.models.trace_error_analysis import ErrorClusterTraces, TraceErrorGroup
from tracer.models.trace_investigation import (
    TraceInvestigationFinding,
    TraceInvestigationGroupingStatus,
    TraceInvestigationSource,
)
from tracer.models.trace_session import TraceSession


@dataclass(frozen=True)
class InvestigationIssue:
    """Expose a v2 finding through the RCA agent's existing issue tool shape."""

    id: uuid.UUID
    category: str | None
    group: str | None
    fix_layer: str | None
    confidence: str | None
    brief: str
    scan_result: SimpleNamespace
    cluster: TraceErrorGroup
    cluster_id: uuid.UUID


def _visible_clusters():
    """Keep legacy/eval groups visible; suppress unsettled F6 groups."""
    return TraceErrorGroup.objects.filter(deleted=False).filter(
        Q(issue_state__isnull=True)
        | Q(issue_state__dirty=False, issue_state__retired=False)
    )


def _current_memberships(cluster_uuid: str):
    """Use the canonical finding junction for F6, without changing legacy/eval."""
    return ErrorClusterTraces.objects.filter(
        cluster_id=cluster_uuid, deleted=False, cluster__deleted=False
    ).filter(
        Q(cluster__issue_state__isnull=True)
        | Q(
            cluster__issue_state__dirty=False,
            cluster__issue_state__retired=False,
            finding__isnull=False,
            finding__deleted=False,
            finding__cluster_id=F("cluster_id"),
            trace_id=F("finding__report__trace_id"),
            finding__report__source=TraceInvestigationSource.OMEGA,
            finding__report__project_id=F("cluster__project_id"),
            finding__report__is_current=True,
            finding__report__deleted=False,
            finding__report__execution_status="completed",
            finding__report__grouping_status=TraceInvestigationGroupingStatus.COMPLETED,
        )
    )


def _current_findings(
    cluster_uuid: str | None = None, trace_uuids: list[str] | None = None
):
    """Only current findings; F6 additionally needs an active matching junction."""
    active_junction = ErrorClusterTraces.objects.filter(
        cluster_id=OuterRef("cluster_id"),
        finding_id=OuterRef("pk"),
        trace_id=OuterRef("report__trace_id"),
        deleted=False,
    )
    qs = (
        TraceInvestigationFinding.objects.filter(
            cluster__deleted=False,
            deleted=False,
            report__deleted=False,
            report__is_current=True,
            report__project_id=F("cluster__project_id"),
        )
        .alias(has_active_junction=Exists(active_junction))
        .filter(
            Q(cluster__issue_state__isnull=True)
            | Q(
                cluster__issue_state__dirty=False,
                cluster__issue_state__retired=False,
                report__source=TraceInvestigationSource.OMEGA,
                report__execution_status="completed",
                report__grouping_status=TraceInvestigationGroupingStatus.COMPLETED,
                has_active_junction=True,
            )
        )
    )
    if cluster_uuid is not None:
        qs = qs.filter(cluster_id=cluster_uuid)
    if trace_uuids is not None:
        qs = qs.filter(report__trace_id__in=trace_uuids)
    return qs


def _as_issue(finding: TraceInvestigationFinding) -> InvestigationIssue:
    return InvestigationIssue(
        id=finding.id,
        category=finding.category or finding.kind,
        group=finding.group_label or finding.cluster.issue_group,
        fix_layer=finding.fix_layer or finding.cluster.fix_layer,
        confidence=finding.confidence,
        brief=finding.statement,
        scan_result=SimpleNamespace(trace_id=finding.report.trace_id),
        cluster=finding.cluster,
        cluster_id=finding.cluster_id,
    )


_FINDING_FIELDS = {
    "category": Coalesce("category", "kind"),
    "group": Coalesce("group_label", "cluster__issue_group"),
    "fix_layer": Coalesce("fix_layer", "cluster__fix_layer"),
    "confidence": F("confidence"),
}


def current_finding_ids_by_trace(
    cluster_uuid: str, trace_uuids: list[str]
) -> dict[str, uuid.UUID]:
    """One active v2 finding per member trace, for RCA provenance links."""
    rows = (
        _current_findings(cluster_uuid, trace_uuids)
        .order_by("report__trace_id", "ordinal", "id")
        .values_list("report__trace_id", "id")
    )
    result: dict[str, uuid.UUID] = {}
    for trace_id, finding_id in rows:
        result.setdefault(str(trace_id), finding_id)
    return result


def list_omega_attributions_for_cluster(
    cluster_uuid: str, limit: int = 8
) -> list[dict[str, object]]:
    """[transitive] Preload Omega v20.9 grounded origin -> symptom span attributions
    for a tenant-validated cluster so the EE cluster-RCA agent starts from verified
    causal chains instead of re-scanning raw spans from scratch.
    """
    findings = list(
        _current_findings(cluster_uuid)
        .select_related("report")
        .prefetch_related("attributions")
        .order_by("-report__recorded_at", "ordinal")[:limit]
    )
    out: list[dict[str, object]] = []
    for f in findings:
        roles: dict[str, dict[str, object]] = {}
        for attr in f.attributions.all():
            roles[attr.role] = {
                "status": attr.status,
                "span_id": attr.span_id,
                "explanation": (attr.explanation or "")[:240],
            }
        out.append(
            {
                "trace_id": str(f.report.trace_id) if f.report.trace_id else None,
                "finding_id": f.finding_id,
                "kind": f.category or f.kind,
                "fix_layer": f.fix_layer,
                "statement": (f.statement or "")[:320],
                "origin": roles.get("origin"),
                "symptom": roles.get("symptom"),
            }
        )
    return out


# ── TraceErrorGroup (the cluster) ────────────────────────────────────────────


def resolve_cluster_context(cluster_ref: str, project_id: str) -> dict | None:
    """[explicit] Resolve a cluster ref (UUID or CharField label) to
    ``{uuid, label, project_id, source, eval_config_id}`` or ``None``.
    ``project_id`` is REQUIRED and enforced on BOTH branches (by id and by
    label), so a foreign-tenant cluster can't resolve and have the agent adopt
    that project."""
    ref = str(cluster_ref)
    qs = (
        _visible_clusters()
        .filter(project_id=project_id)
        .only("id", "cluster_id", "project_id", "source", "eval_config_id")
    )
    try:
        uuid.UUID(ref)
        row = qs.filter(id=ref).first()
    except (ValueError, AttributeError):
        row = qs.filter(cluster_id=ref).first()
    if row is None:
        return None
    return {
        "uuid": str(row.id),
        "label": row.cluster_id,
        "project_id": str(row.project_id),
        "source": row.source,
        "eval_config_id": str(row.eval_config_id) if row.eval_config_id else None,
    }


def get_cluster_for_read(cluster_uuid: str, project_id: str) -> TraceErrorGroup | None:
    """[explicit] The cluster row for ``read(cluster)``. ``None`` if absent.
    select_related('eval_config') — caller reads ``group.eval_config.name``."""
    return (
        _visible_clusters()
        .select_related("eval_config")
        .only(
            "id",
            "cluster_id",
            "source",
            "title",
            "status",
            "issue_group",
            "issue_category",
            "fix_layer",
            "priority",
            "error_count",
            "unique_traces",
            "total_events",
            "first_seen",
            "last_seen",
            "combined_impact",
            "combined_description",
            "trace_impact",
            "external_issue_url",
            "external_issue_id",
            "eval_config__id",
            "eval_config__name",
            "eval_target_type",
            "success_trace_id",
        )
        .filter(id=cluster_uuid, project_id=project_id)
        .first()
    )


# ── ErrorClusterTraces (membership junction — transitive scope) ──────────────


def cluster_member_trace_ids(cluster_uuid: str) -> list[str]:
    """[transitive] Distinct trace_ids of the cluster's TRACE members. Reads the
    trace_id COLUMN (never the PG Trace FK). Session members resolve separately."""
    rows = (
        _current_memberships(cluster_uuid)
        .filter(trace_id__isnull=False)
        .values_list("trace_id", flat=True)
        .distinct()
    )
    return [str(t) for t in rows if t is not None]


def cluster_member_session_ids(cluster_uuid: str) -> list[str]:
    """[transitive] Distinct trace_session_ids of the cluster's SESSION members."""
    rows = (
        _current_memberships(cluster_uuid)
        .filter(trace_session__isnull=False)
        .values_list("trace_session_id", flat=True)
        .distinct()
    )
    return [str(r) for r in rows if r]


def cluster_memberships(
    cluster_uuid: str, trace_uuids: list[str]
) -> list[ErrorClusterTraces]:
    """[transitive] Junction rows for the given traces, newest-first, for
    provenance. Caller reads trace_id / eval_logger_id / created_at."""
    return list(
        _current_memberships(cluster_uuid)
        .filter(trace_id__in=trace_uuids)
        .only("trace_id", "eval_logger_id", "created_at")
        .order_by("-created_at")
    )


def count_cluster_eval_members(cluster_uuid: str) -> int:
    """[transitive] Distinct eval-logger members of the cluster (manifest count)."""
    return (
        _current_memberships(cluster_uuid)
        .filter(eval_logger__isnull=False)
        .values("eval_logger")
        .distinct()
        .count()
    )


# ── Canonical investigation findings (Omega and backfilled legacy scans) ─────


def count_scan_issue_traces_by(
    cluster_uuid: str, trace_uuids: list[str], field_name: str
) -> list[CountBucket]:
    """[transitive] DISTINCT-trace counts grouped by ``field_name`` (trace_count
    metric over scan issues)."""
    rows = (
        _current_findings(cluster_uuid, trace_uuids)
        .annotate(bucket_key=_FINDING_FIELDS[field_name])
        .values("bucket_key")
        .annotate(c=Count("report__trace_id", distinct=True))
    )
    return [CountBucket(key=r["bucket_key"], count=r["c"]) for r in rows]


def count_scan_issues_by(
    cluster_uuid: str, trace_uuids: list[str], field_name: str
) -> tuple[list[CountBucket], int]:
    """[transitive] ISSUE counts grouped by ``field_name`` + the total issue count
    (scan_issue_count metric)."""
    qs = _current_findings(cluster_uuid, trace_uuids)
    total = qs.count()
    rows = (
        qs.annotate(bucket_key=_FINDING_FIELDS[field_name])
        .values("bucket_key")
        .annotate(c=Count("id"))
    )
    return [CountBucket(key=r["bucket_key"], count=r["c"]) for r in rows], total


def list_cluster_scan_issues(
    cluster_uuid: str, trace_uuids: list[str], offset: int, limit: int
) -> tuple[list[InvestigationIssue], int]:
    """[transitive] A page of scanner findings (newest-first) + total.

    Both Omega and backfilled legacy scans read the active normalized finding.
    """
    qs = _current_findings(cluster_uuid, trace_uuids)
    total = qs.count()
    rows = qs.select_related("cluster", "report").order_by("-created_at", "-id")[
        offset : offset + limit
    ]
    return [_as_issue(f) for f in rows], total


def _matching_scan_issues(cluster_uuid: str, trace_uuids: list[str], query: str):
    return _current_findings(cluster_uuid, trace_uuids).filter(
        Q(statement__icontains=query)
        | Q(kind__icontains=query)
        | Q(category__icontains=query)
        | Q(group_label__icontains=query)
        | Q(cluster__issue_group__icontains=query)
    )


def search_cluster_scan_issues(
    cluster_uuid: str, trace_uuids: list[str], query: str, limit: int
) -> list[InvestigationIssue]:
    """[transitive] Scan issues matching ``query`` (brief / category / group),
    capped at ``limit``."""
    rows = (
        _matching_scan_issues(cluster_uuid, trace_uuids, query)
        .select_related("cluster", "report")
        .order_by("-created_at", "-id")[:limit]
    )
    return [_as_issue(f) for f in rows]


def count_matching_scan_issues(
    cluster_uuid: str, trace_uuids: list[str], query: str
) -> tuple[int, int]:
    """[transitive] Total matching scan issues and distinct matched traces."""
    agg = _matching_scan_issues(cluster_uuid, trace_uuids, query).aggregate(
        total=Count("id"),
        matched_traces=Count("report__trace_id", distinct=True),
    )
    return int(agg["total"] or 0), int(agg["matched_traces"] or 0)


def count_cluster_scan_issues(cluster_uuid: str, trace_uuids: list[str]) -> int:
    """[transitive] Total scan issues in the cluster scope (manifest count)."""
    return _current_findings(cluster_uuid, trace_uuids).count()


def get_scan_issue_for_read(
    issue_uuid: str, project_id: str
) -> InvestigationIssue | None:
    """[explicit] Read one finding by ID, with an explicit project guard."""
    finding = (
        _current_findings()
        .filter(
            id=issue_uuid,
            cluster__project_id=project_id,
            report__project_id=project_id,
        )
        .select_related("cluster", "report")
        .first()
    )
    return _as_issue(finding) if finding is not None else None


# ── EvalLogger (eval results — no project FK; scope_q from eval_rows_for_project_q)


def _project_eval_rows_q(project_id: str, target_fk: str, target_model) -> Q:
    """Eval rows of ``project_id`` on a target (trace or session) id.

    - the eval's config belongs to ``project_id`` (an eval runs its own
      project's config over that project's data), and the PG target row for
      the id, when one exists, is ``project_id``'s. Collector traces and
      sessions have no PG row, so its absence does not exclude the eval;
    - an eval with no config is kept only when the PG target row exists and
      is ``project_id``'s.
    """
    pg_row = target_model._base_manager.filter(pk=OuterRef(target_fk))
    owns_pg_row = Q(Exists(pg_row.filter(project_id=project_id)))
    no_pg_row = ~Q(Exists(pg_row))
    own_config = Q(custom_eval_config__project_id=project_id)
    no_config = Q(custom_eval_config__isnull=True)
    return (own_config & (owns_pg_row | no_pg_row)) | (no_config & owns_pg_row)


def eval_rows_for_project_q(
    project_id: str, trace_ids: list[str], session_ids: list[str] | None = None
) -> Q:
    """[explicit] EvalLogger filter: ``project_id``'s eval rows on ``trace_ids``
    (span/trace targets) and, when given, on ``session_ids`` (session targets).

    Trace and session ids are unique only within a project: another project
    can hold the same id, with its own eval rows on it. A cluster's member ids
    therefore do not scope an eval read on their own; every row also has to
    belong to ``project_id`` (see ``_project_eval_rows_q``). This is the
    ``scope_q`` the eval selectors below take.

    ``ValueError`` without a project."""
    if not project_id or not str(project_id).strip():
        raise ValueError("project_id is required for an eval read")
    q = Q(trace_id__in=list(trace_ids)) & _project_eval_rows_q(
        project_id, "trace_id", Trace
    )
    if session_ids:
        q |= Q(trace_session_id__in=list(session_ids)) & _project_eval_rows_q(
            project_id, "trace_session_id", TraceSession
        )
    return q


def count_cluster_eval_metrics(scope_q: Q) -> list[CountBucket]:
    """[transitive] DISTINCT eval-row counts grouped by eval-config name, scoped by
    ``scope_q`` (``eval_rows_for_project_q``, via the agent's _eval_scope_q)."""
    rows = (
        EvalLogger.objects.filter(scope_q, deleted=False)
        .values("custom_eval_config__name")
        .annotate(c=Count("id", distinct=True))
    )
    return [CountBucket(key=r["custom_eval_config__name"], count=r["c"]) for r in rows]


def list_cluster_eval_results(
    scope_q: Q, offset: int, limit: int
) -> tuple[list[EvalLogger], int]:
    """[transitive] A page of the cluster's eval rows (newest-first) + total.
    select_related('custom_eval_config') — caller reads ``er.custom_eval_config.name``."""
    qs = EvalLogger.objects.filter(scope_q, deleted=False)
    total = qs.count()
    rows = list(
        qs.select_related("custom_eval_config")
        .only(
            "id",
            "trace_id",
            "output_str",
            "output_float",
            "output_bool",
            "output_str_list",
            "error",
            "eval_explanation",
            "custom_eval_config__id",
            "custom_eval_config__name",
        )
        .order_by("-created_at")[offset : offset + limit]
    )
    return rows, total


def trace_eval_results(project_id: str, trace_uuid: str) -> list[EvalLogger]:
    """[explicit] ``project_id``'s eval rows for ONE trace.

    The spans read that ``_read_trace`` runs first does not scope this read: it
    only proves ``project_id`` has some span under the trace id, and another
    project can hold the same id with its own eval rows on it. The read carries
    its own project guard, ``eval_rows_for_project_q``.

    ``ValueError`` without a project. select_related('custom_eval_config')."""
    return list(
        EvalLogger.objects.filter(
            eval_rows_for_project_q(project_id, [trace_uuid]), deleted=False
        )
        .select_related("custom_eval_config")
        .only(
            "id",
            "output_str",
            "output_float",
            "output_bool",
            "output_str_list",
            "eval_explanation",
            "error",
            "custom_eval_config__id",
            "custom_eval_config__name",
        )
    )


def get_eval_result_for_read(scope_q: Q, eval_uuid: str) -> EvalLogger | None:
    """[transitive] One eval row for ``read(eval_result)`` — the ``scope_q`` is the
    project guard (membership in this cluster's evidence on this project's spans,
    see the agent's _project_eval_scope_q). ``None`` if absent.
    select_related('custom_eval_config')."""
    return (
        EvalLogger.objects.filter(scope_q)
        .select_related("custom_eval_config")
        .only(
            "id",
            "trace_id",
            "observation_span_id",
            "target_type",
            "output_str",
            "output_float",
            "output_bool",
            "output_str_list",
            "eval_explanation",
            "error",
            "error_message",
            "results_tags",
            "eval_tags",
            "custom_eval_config__id",
            "custom_eval_config__name",
        )
        .filter(id=eval_uuid, deleted=False)
        .first()
    )


# ── Single explicit-scope reads ──────────────────────────────────────────────


def get_eval_config_for_read(cfg_uuid: str, project_id: str) -> CustomEvalConfig | None:
    """[explicit] One eval config for ``read(eval_config)``. ``None`` if absent.
    select_related('eval_template')."""
    return (
        CustomEvalConfig.objects.select_related("eval_template")
        .only(
            "id",
            "name",
            "model",
            "config",
            "mapping",
            "filters",
            "error_localizer",
            "eval_template__id",
            "eval_template__name",
        )
        .filter(id=cfg_uuid, project_id=project_id, deleted=False)
        .first()
    )


def get_version_for_read(ver_uuid: str, project_id: str) -> ProjectVersion | None:
    """[explicit] One project version for ``read(version)``. ``None`` if absent."""
    return (
        ProjectVersion.objects.only("id", "name", "created_at")
        .filter(id=ver_uuid, project_id=project_id, deleted=False)
        .first()
    )
