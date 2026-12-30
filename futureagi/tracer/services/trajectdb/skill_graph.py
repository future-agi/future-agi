"""The Observe graph split by skill version: one series for each version whose
load is in the window.

A series is of whole traces. The load decides the version and the bucket; cost
and tokens are those of the entire trace, wherever its spans lie, and the root is
looked for in the window and a day on either side (``ROOT_MARGIN``). So a
trace that loaded two versions counts in both series, and the series do not add
up to the graph without a split.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from datetime import timedelta
from typing import Any

from django.conf import settings
from django.core.cache import cache

from tracer.services.read_deadlines import ReadDeadline, ReadDeadlineExceeded

from .graph_dispatch import _label_ids, _service
from .query_builders.dashboard_view_helpers import bucket_sql, to_ns
from .query_builders.graph_charts import GridChartReader
from .query_builders.skill_runtime import RuntimeReadSession, identity_keys
from .query_builders.trace_skills import (
    _NEGATIVE,
    SKILL_FILTER_COLUMNS,
    SkillTraceFilter,
    UnsupportedFilterShapeError,
    is_skill_filter,
)
from .query_builders.why_events import from_ns
from .skill_bounds import SkillEvidenceWindow

# Not that of the span graphs: these metrics have other populations.
CACHE_NAMESPACE = "observe-skill-version-graph-v3"
CACHE_SECONDS = 30
WALL_MS = 3000
MAX_VERSIONS = 10_000
MAX_ROWS = 10_000
MAX_SERIES = 50
# How far outside the window a trace's root is looked for, as the eval charts do.
# Finding roots reads each span whole: over all of a project's 210,000 spans that
# took 4 of the graph's 5 seconds. A trace with its root further away is counted
# as incomplete; its cost and tokens are whole all the same.
ROOT_MARGIN = timedelta(days=1)
# metric id -> (its column of the statement, name, statistic)
METRICS = {
    "latency": ("latency_p95", "Root latency p95 (ms)", "p95"),
    "cost": ("cost_per_trace", "Cost per trace ($)", "mean"),
    "tokens": ("tokens_per_trace", "Tokens per trace", "mean"),
    "total_tokens": ("tokens_per_trace", "Tokens per trace", "mean"),
    "traffic": ("traces", "Traces", "count"),
    "error_rate": ("failed_percentage", "Failed requests (%)", "percentage"),
}


def skill_graph_cache_key(
    *, project_id, organization_id, workspace_id, filters, interval, metric_id
) -> str:
    identity = {
        "project": str(project_id),
        "organization": str(organization_id),
        "workspace": str(workspace_id),
        "filters": filters,
        "interval": interval,
        "metric": metric_id,
        "split_by": "skill_version",
    }
    # A kept series must not outlive a change of which loads count.
    if denied := getattr(settings, "SKILLS_LOAD_VIA_DENYLIST", None):
        identity["load_via_denylist"] = str(
            sorted((str(scope), sorted(vias)) for scope, vias in denied.items())
            if isinstance(denied, Mapping)
            else denied
        )
    text = json.dumps(identity, sort_keys=True, default=str)
    return f"{CACHE_NAMESPACE}:{hashlib.sha256(text.encode()).hexdigest()}"


def published_versions(
    project_id: str,
) -> tuple[list[tuple[str, str, str]], dict[str, str]]:
    """The ``(skill, version, digest)`` identities the project's workspace
    published, and each version's label. A load that names another identity is
    not evidence of a skill."""
    from django.db.models import F

    from model_hub.selectors.skills_hub_v12 import cohort_skill_versions
    from tracer.models.project import Project

    project = (
        Project.no_workspace_objects.filter(
            id=project_id,
            deleted=False,
            workspace__organization_id=F("organization_id"),
        )
        .values("organization_id", "workspace_id")
        .first()
    )
    if not project:
        return [], {}
    rows = list(
        cohort_skill_versions(
            organization_id=project["organization_id"],
            workspace_ids=[project["workspace_id"]],
        ).values_list("skill_id", "id", "digest", "number", "skill__name")[
            : MAX_VERSIONS + 1
        ]
    )
    if len(rows) > MAX_VERSIONS:
        raise UnsupportedFilterShapeError(
            "Skill cohort catalog is too large for this read"
        )
    return (
        [(str(skill), str(version), digest) for skill, version, digest, _, _ in rows],
        {str(version): f"{name} v{number}" for _, version, _, number, name in rows},
    )


class _VersionLoads(SkillTraceFilter):
    """The SKILL filters as a choice of traces, which they are everywhere, and
    as a choice of loads. A split of a selected version must not bring in other
    versions only because the same traces loaded them too."""

    def __init__(
        self,
        project_id: str,
        filters: Sequence[Mapping[str, Any]],
        window: SkillEvidenceWindow,
        identities: Sequence[Sequence[Any]],
        exclusions: Any = None,
    ) -> None:
        self._selected: list[str] = []
        self._any_loaded_group = False
        super().__init__(project_id, filters, window, identities, exclusions)
        if "loaded" not in self._outcomes:
            self.params["verified"] = identity_keys(identities)
            self.ctes.append(
                f"loaded AS (SELECT * FROM {self._loads.rows_sql()} AS every_load "  # noqa: S608
                "WHERE identity_key IN {verified:Array(String)})"
            )
        # A failed load names no version. Groups of failures alone have none.
        self.names_no_version = bool(self.groups) and not self._any_loaded_group

    def _add_group(self, members: Sequence[Mapping[str, Any]]) -> None:
        super()._add_group(members)
        if any(
            item["column_id"] == "skill.load_result"
            and item["filter_config"]["filter_value"] == "failed"
            for item in members
        ):
            return
        self._any_loaded_group = True
        selectors, tests = [], []
        for item in members:
            if item["column_id"] == "skill.file":
                tests.append(f"countIf({self._file_sql(item)}) > 0")
            elif (
                SKILL_FILTER_COLUMNS[item["column_id"]][0] is not None
                and item["filter_config"]["filter_op"] not in _NEGATIVE
            ):
                selectors.append(self._load_sql(item, failed=False))
        if selectors:
            tests.append(f"countIf({' AND '.join(selectors)}) > 0")
        if tests:
            self._selected.append(f"({' AND '.join(tests)})")

    def loads_sql(self) -> str:
        """``trace_id``, ``cohort_key`` and ``load_start`` of each load, whose
        batches may each be a span."""
        return (
            "SELECT trace_id, skill_version_id AS cohort_key, "  # noqa: S608
            "min(start_time) AS load_start FROM loaded "
            "GROUP BY trace_id, skill_id, skill_version_id, evidence "
            f"HAVING {' OR '.join(self._selected) or '1 = 1'}"
        )


def skill_version_statement(
    reader: GridChartReader,
    filters: Sequence[Mapping[str, Any]],
    identities: Sequence[Sequence[Any]],
    exclusions: Any = None,
) -> tuple[str, dict[str, Any]] | None:
    """One row for each version and bucket that has a trace, or None where the
    filters leave no version. ``reader`` has the filters that are not of a skill."""
    window = SkillEvidenceWindow.from_bounds(reader.start, reader.end, filters)
    skills = [item for item in filters if is_skill_filter(item)]
    loads = _VersionLoads(reader.project_id, skills, window, identities, exclusions)
    if loads.names_no_version or not identities or len(loads.root_statuses) > 1:
        return None
    params = {
        **loads.params,
        "root_start_ns": to_ns(reader.start - ROOT_MARGIN),
        "root_end_ns": to_ns(reader.end + ROOT_MARGIN),
    }
    chosen = [loads.traces_sql()] if skills else []
    if (others := reader.chosen_traces()) is not None:
        sql, bound = others
        if clash := params.keys() & bound.keys():
            raise ValueError(f"parameters named twice: {sorted(clash)}")
        chosen.append(sql)
        params.update(bound)
    kept = "".join(
        f" LEFT SEMI JOIN (SELECT DISTINCT trace_id AS kept_{index} FROM ({sql}) AS c{index})"  # noqa: S608
        f" AS k{index} ON k{index}.kept_{index} = loads.trace_id"
        for index, sql in enumerate(chosen)
    )
    # The request of a trace is its earliest root, as in the skill's own metrics.
    # Totals are those of every trace: that takes a hundredth of the time of
    # choosing the cohort's spans first.
    outcome = "".join(
        f" AND root_status {'=' if status == 'error' else '!='} 'ERROR'"
        for status in loads.root_statuses
    )
    bucket = bucket_sql(reader.interval, "load_start", reader.start, reader.end)
    ctes = ",\n".join(
        [
            *loads.ctes,
            f"loads AS ({loads.loads_sql()})",
            f"""cohorts AS (
                SELECT DISTINCT loads.trace_id AS member, loads.cohort_key AS cohort_key,
                    {bucket} AS time_bucket
                FROM loads{kept}
            )""",
        ]
    )
    sql = f"""
        WITH {ctes}, totals AS (
            SELECT trace_id AS total_of, sum(cost_usd) AS trace_cost,
                sum(total_tokens) AS trace_tokens
            FROM spans
            WHERE project_id IN {{skill_project_ids:Array(String)}} AND is_deleted = 0
            GROUP BY trace_id
        ), roots AS (
            SELECT trace_id AS root_of,
                argMin(status, tuple(start_ns, span_id)) AS root_status,
                argMin(duration_ms, tuple(start_ns, span_id)) AS root_latency
            FROM (
                SELECT trace_id, span_id, start_ns, parent_span_id, status, duration_ms
                FROM spans
                WHERE project_id IN {{skill_project_ids:Array(String)}}
                  AND is_deleted = 0
                  AND start_ns >= {{root_start_ns:Int64}} AND start_ns < {{root_end_ns:Int64}}
            ) AS project_spans
            WHERE ifNull(parent_span_id, '') = ''
            GROUP BY trace_id
        )
        SELECT cohorts.time_bucket AS time_bucket, cohorts.cohort_key AS cohort_key,
            count() AS traces, countIf(root_of IS NULL) AS incomplete,
            countIf(root_status = 'ERROR') AS failed,
            quantileExactIf(0.95)(root_latency, root_of IS NOT NULL) AS latency_p95,
            sum(trace_cost) AS cost, sum(trace_tokens) AS tokens
        FROM cohorts
        INNER JOIN totals ON totals.total_of = cohorts.member
        LEFT JOIN roots ON roots.root_of = cohorts.member
        WHERE 1 = 1{outcome}
        GROUP BY cohorts.time_bucket, cohorts.cohort_key
        ORDER BY time_bucket, cohort_key
        LIMIT {MAX_ROWS + 1}
    """  # noqa: S608 - fragments built in code; values are bound
    return sql, params


def _value(row: Mapping[str, Any], column: str) -> Any:
    traces = int(row["traces"])
    rooted = traces - int(row["incomplete"])
    if column == "traces":
        return traces
    if column == "latency_p95":
        return row["latency_p95"] if rooted else None
    if column == "failed_percentage":
        return round(100 * int(row["failed"]) / rooted, 9) if rooted else None
    total = row["cost" if column == "cost_per_trace" else "tokens"]
    return round(float(total or 0) / traces, 9)


def fetch_skill_version_graph(
    *,
    analytics,
    project_id,
    organization_id,
    workspace_id,
    filters,
    interval,
    metric_id,
    timeout_ms,
    refresh=False,
) -> dict[str, Any]:
    metric_id = str(metric_id).lower()
    if metric_id not in METRICS:
        raise UnsupportedFilterShapeError(
            "This metric does not support skill-version cohorts"
        )
    filters = list(filters or [])
    key = skill_graph_cache_key(
        project_id=project_id,
        organization_id=organization_id,
        workspace_id=workspace_id,
        filters=filters,
        interval=interval,
        metric_id=metric_id,
    )
    if not refresh and (kept := cache.get(key)) is not None:
        return kept
    deadline = ReadDeadline.start(min(int(timeout_ms), WALL_MS))
    from tracer.services.topics.observe_filter import refuse_too_large, with_topic_units

    others = [item for item in filters if not is_skill_filter(item)]
    # An Insights topic stands for its units, as on the graph without a split.
    refuse_too_large(str(project_id), others)
    others = with_topic_units(str(project_id), others)
    reader = GridChartReader(
        str(project_id),
        others,
        interval,
        annotation_label_ids=_label_ids(str(project_id), others),
        organization_id=organization_id,
    )
    identities, labels = published_versions(str(project_id))
    statement = skill_version_statement(reader, filters, identities)
    rows = (
        RuntimeReadSession(_service(analytics), deadline=deadline)
        .execute(statement)
        .data
        if statement
        else []
    )
    column, name, statistic = METRICS[metric_id]
    found: dict[str, dict[str, dict[str, Any]]] = {}
    for row in rows:
        timestamp = from_ns(row["time_bucket"]).isoformat()
        found.setdefault(str(row["cohort_key"]), {})[timestamp] = {
            "timestamp": timestamp,
            "value": _value(row, column),
            "primary_traffic": int(row["traces"]),
            "traces": int(row["traces"]),
            "incomplete": int(row["incomplete"]),
        }
    # Never a cut-off population: too much is an error that asks for less.
    if (
        len(rows) > MAX_ROWS
        or len(found) > MAX_SERIES
        or len(found) * len(reader.buckets) > MAX_ROWS
    ):
        raise ReadDeadlineExceeded("Skill graph exceeds interactive response size")
    nothing = {
        "value": 0 if metric_id == "traffic" else None,
        "primary_traffic": 0,
        "traces": 0,
        "incomplete": 0,
    }
    response = {
        "metric_name": name,
        "metric_statistic": statistic,
        # Cohorts overlap, so there is no sum to give as the one series.
        "data": [],
        "series": [
            {
                "version_id": version,
                "label": labels.get(version, "Unknown skill"),
                "data": [
                    points.get(bucket, {"timestamp": bucket, **nothing})
                    for bucket in reader.buckets
                ],
            }
            for version, points in found.items()
        ],
        "split_by": "skill_version",
        "totals_note": "cohorts overlap; not additive",
        "query_complete": True,
        "query_exact": True,
        "query_sampled": False,
        "query_status": "complete",
        "query_provenance": "bounded_candidates",
    }
    cache.set(key, response, timeout=CACHE_SECONDS)
    return response


__all__ = ["fetch_skill_version_graph", "skill_graph_cache_key"]
