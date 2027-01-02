"""Shared usage/comparison projections over bounded, authoritative runtime facts.

A request owns one CH deadline. The fact sentinel fails closed rather than
publishing sampled counts. Cohorts are sets of (project, trace), never sums of
version/agent aggregates. Postgres supplies every navigable catalogue identity.
"""

import json
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import UTC, timedelta
from math import isfinite
from time import monotonic
from typing import Any
from uuid import UUID

from django.db.models import F, OuterRef, Subquery
from django.utils import timezone

from model_hub.models.skills_hub import (
    HubSkillLabelEvent,
    HubSkillUsageDaily,
    HubSkillVersion,
)
from model_hub.models.skills_hub_v12 import (
    HubSkillContextBinding,
    HubSkillContextDependency,
)
from model_hub.selectors.skills_hub_v12 import get_resource, resources_for_scope
from model_hub.services.skills_hub.consequences import consequence_payload
from model_hub.services.skills_hub.errors import SkillsHubError
from model_hub.services.skills_hub.runtime_files import (
    map_load_files,
    read_count,
    version_file_index,
)
from model_hub.services.skills_hub.runtime_reads import (
    CATALOG_LIMIT,
    cursor_after,
    cursor_pin,
    next_cursor,
    projects_in_scope,
    query_identity,
)
from model_hub.services.skills_hub.runtime_usage import (
    MAX_PROJECTS,
    MIN_EVALUATED,
    MIN_TRACES,
    TOTALS_NOTE,
    ProjectScope,
    adoption_state,
    agent_identity,
    closure_diff,
    counts_verdict,
    merge_verdict_counts,
    move_windows,
    read_runtime_statement,
    regression_verdict,
    runtime_diagnosis,
    verdict_counts,
)
from model_hub.services.skills_hub.usage import can_record
from model_hub.services.skills_hub.v11.principals import require_scope_access
from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.services.clickhouse import runtime_cohorts
from tracer.services.clickhouse.query_builders.base import _unix_microseconds
from tracer.services.clickhouse.read_budget import ReadDeadline
from tracer.services.clickhouse.v2.query_builders.skill_runtime import (
    MEMBER_LOAD_LIMIT,
    MEMBER_TRACE_ID_MAX_LENGTH,
    RuntimeReadSession,
    SkillRuntimeQueryBuilder,
)
from tracer.services.clickhouse.v2.query_service import V2AnalyticsQueryService
from tracer.utils.skill_files_read import valid_ordinals

FACT_LIMIT = 20000
# Per-file read entries one group_by=file read may map (loads x entries).
FILE_ENTRY_LIMIT = 131_072


def cohort_filter(project_id, trace_ids, *, latency_window=None):
    try:
        return runtime_cohorts.cohort_filter(
            project_id, trace_ids, latency_window=latency_window
        )
    except Exception as exc:
        raise SkillsHubError(
            "runtime_read_unavailable",
            "Runtime trace links are temporarily unavailable. Try again.",
            status=503,
        ) from exc


def uuid_values(values):
    result = set()
    for value in values:
        try:
            result.add(str(UUID(str(value))))
        except (ValueError, TypeError):
            continue
    return result


def utc_row(row):
    # Both supported CH clients may return naive values for a UTC DateTime64.
    # Make that storage timezone explicit before comparing to HTTP windows.
    value = row.get("start_time")
    if value is not None and timezone.is_naive(value):
        return {**row, "start_time": value.replace(tzinfo=UTC)}
    return row


def trace_key(row):
    return str(row["project_id"]), row["trace_id"]


def load_key(row):
    return trace_key(row), str(row["skill_version_id"]), row.get("evidence", "")


def distinct_loads(rows):
    """One vote per logical load. The first read supplies cached and metadata."""
    groups = {}
    for row in sorted(rows, key=lambda r: (r["start_time"], r["span_id"])):
        key = load_key(row)
        if key not in groups:
            groups[key] = dict(row)
        if row.get("root_file"):
            groups[key]["root_file"] = True
    return groups


def agent_key(row):
    return str(row["project_id"]), row["service_name"], row["agent_name"]


def quantile(values, fraction):
    values = sorted(values)
    return values[min(int(len(values) * fraction), len(values) - 1)] if values else None


def mean(values):
    return sum(values) / len(values) if values else None


def number(value):
    value = float(value or 0)
    return value if isfinite(value) else 0.0


class RuntimeFacts:
    def __init__(
        self,
        *,
        principal=None,
        workspace,
        query,
        session=None,
        scope=None,
        resource=None,
    ):
        # Request reads pass the current principal. The scheduled consequence job
        # has no principal; it passes the skill's own explicit scope and the
        # resource it already loaded, which must belong to that scope.
        if (principal is None) == (scope is None):
            raise ValueError("Pass exactly one of principal or scope.")
        self.query, self.principal = query, principal
        self.scope = scope or principal.scope
        if resource is not None:
            if (
                resource.organization_id != self.scope.organization_id
                or resource.workspace_id != self.scope.workspace_id
            ):
                raise SkillsHubError(
                    "resource_not_found", "Resource not found.", status=404
                )
            self.resource = resource
        elif query.get("resource_id"):
            if principal is None:
                raise ValueError("A scoped read must pass its resource.")
            self.resource = get_resource(
                principal=principal,
                resource_id=query["resource_id"],
                kind=query["kind"],
            )
        else:
            self.resource = None
        evidence = query.get("_library_evidence", False)
        requested = query.get("project_ids")
        if query.get("project_id"):
            if requested is not None and str(query["project_id"]) not in requested:
                raise SkillsHubError(
                    "invalid_runtime_query",
                    "The agent project must be selected.",
                    status=400,
                )
            requested = [str(query["project_id"])]
        projects = projects_in_scope(
            principal=principal, workspace=workspace, scope=self.scope
        )
        if requested is not None:
            # An explicit selection loads only the requested ids from the
            # authorized catalogue. ProjectScope.select still refuses the read
            # when any requested id is missing from that catalogue.
            projects = projects.filter(pk__in=sorted(uuid_values(requested)))
        project_rows = projects.values_list("pk", "name")
        if evidence:
            # Library evidence reads one past the cap so ProjectScope can flag
            # truncation without loading every project in the workspace.
            project_rows = project_rows[: MAX_PROJECTS + 1]
        all_projects = {str(pk): name for pk, name in project_rows}
        scope = ProjectScope.select(
            workspace_ids=all_projects,
            readable_ids=all_projects,
            requested_ids=requested,
        )
        self.projects = {key: all_projects[key] for key in scope.project_ids}
        self.truncated = scope.truncated
        skills = resources_for_scope(scope=self.scope, kind="skill")
        if self.resource is not None and self.resource.kind == "skill":
            skills = skills.filter(pk=self.resource.pk)
        if query.get("_context_comparison"):
            skills = skills.none()
        if query.get("skill_ids"):
            skills = skills.filter(pk__in=query["skill_ids"])
            if not evidence and skills.count() != len(query["skill_ids"]):
                raise SkillsHubError(
                    "runtime_resource_not_found",
                    "A skill cannot be opened.",
                    status=404,
                )
        self.selected_skills = {str(row.pk): row for row in skills[: CATALOG_LIMIT + 1]}
        if len(self.selected_skills) > CATALOG_LIMIT:
            raise SkillsHubError(
                "runtime_read_too_large",
                "Choose skills to narrow this read.",
                status=503,
            )
        self.context_version = None
        if self.resource and self.resource.kind == "agent_context":
            self.context_version = (
                self.resource.versions.filter(pk=query["context_version_id"]).first()
                if query.get("context_version_id")
                else self.resource.versions.order_by("-number").first()
            )
            if query.get("context_version_id") and self.context_version is None:
                raise SkillsHubError(
                    "runtime_resource_not_found",
                    "This context version cannot be opened.",
                    status=404,
                )
        version_rows = HubSkillVersion.objects.filter(skill__in=skills)
        if evidence:
            version_rows = version_rows.only("id", "skill_id", "number", "digest")
        else:
            version_rows = version_rows.select_related("skill").prefetch_related(
                "labels"
            )
        versions = list(version_rows.order_by("id")[: CATALOG_LIMIT + 1])
        if len(versions) > CATALOG_LIMIT:
            raise SkillsHubError(
                "runtime_read_too_large",
                "Choose a skill to narrow this read.",
                status=503,
            )
        self.versions = {str(row.pk): row for row in versions}
        if query.get("version_ids") and not set(query["version_ids"]).issubset(
            self.versions
        ):
            raise SkillsHubError(
                "invalid_runtime_query",
                "A version is not in this resource scope.",
                status=400,
            )
        self.skills = self.selected_skills
        self.contexts = (
            {}
            if evidence
            else {
                str(row.pk): row
                for row in resources_for_scope(scope=self.scope, kind="agent_context")[
                    : CATALOG_LIMIT + 1
                ]
            }
        )
        if len(self.contexts) > CATALOG_LIMIT:
            raise SkillsHubError(
                "runtime_read_too_large", "Too many contexts for this read.", status=503
            )
        self.session = session or RuntimeReadSession(
            V2AnalyticsQueryService(), deadline=ReadDeadline.start(3000)
        )
        self.loads, self.failed, self.spans, self.evals, self.mismatches = (
            [],
            [],
            [],
            [],
            [],
        )
        self.configs = {}
        self.spans_by_trace = defaultdict(list)
        self.evals_by_trace = defaultdict(list)
        self.metrics_cache = {}
        self.unmanaged_only_reads = self.unmanaged_only_dropped = 0

    def read(self, start, end):
        self.start, self.end = start, end
        if not self.projects or start == end:
            return self
        builder = SkillRuntimeQueryBuilder(
            project_ids=self.projects, start=start, end=end
        )
        identities = [
            (str(v.skill_id), str(v.pk), v.digest)
            for v in self.versions.values()
            if not self.query.get("version_ids")
            or str(v.pk) in self.query["version_ids"]
        ]
        agent = (
            (
                str(self.query["project_id"]),
                self.query.get("service", ""),
                self.query.get("agent", ""),
            )
            if "service" in self.query or "agent" in self.query
            else None
        )
        options = {
            "identities": identities,
            "skill_names": [s.name for s in self.skills.values()],
            "label": self.query.get("label"),
            "context_id": self.resource.pk
            if self.resource is not None and self.resource.kind == "agent_context"
            else None,
            "agent": agent,
        }
        if not self.query.get("_context_comparison"):
            # Only the file breakdown needs the batches returned to the API.
            files_read = self.query.get("group_by") == "file"
            self.loads = read_runtime_statement(
                self.session,
                builder.build_usage_loads(**options, files_read=files_read),
                max_rows=FACT_LIMIT,
            )
            self.failed = read_runtime_statement(
                self.session,
                builder.build_usage_loads(**options, failed=True),
                max_rows=FACT_LIMIT,
            )
            mismatch_options = {
                **options,
                "identities": [
                    (str(v.skill_id), str(v.pk), v.digest)
                    for v in self.versions.values()
                ],
            }
            self.mismatches = read_runtime_statement(
                self.session,
                builder.build_usage_loads(**mismatch_options, mismatch=True),
                max_rows=FACT_LIMIT,
            )
            if self.query.get("version_ids"):
                self.mismatches = [
                    row
                    for row in self.mismatches
                    if str(row["skill_version_id"]) in self.query["version_ids"]
                ]
        if self.query.get("context_version_id"):
            self.mismatches = [
                row
                for row in self.mismatches
                if str(row["context_version_id"])
                == str(self.query["context_version_id"])
            ]
            self.loads = [
                row
                for row in self.loads
                if str(row["context_version_id"])
                == str(self.query["context_version_id"])
            ]
            self.failed = [
                row
                for row in self.failed
                if str(row["context_version_id"])
                == str(self.query["context_version_id"])
            ]
        if self.query.get("_context_comparison"):
            assert self.resource is not None  # An authorized context comparison.
            context_versions = self.resource.versions.all()
            self.loads = read_runtime_statement(
                self.session,
                builder.build_context_members(
                    resource_id=self.resource.pk,
                    identities=[
                        (str(self.resource.pk), str(row.pk), row.digest)
                        for row in context_versions
                    ],
                ),
                max_rows=FACT_LIMIT,
            )
        if self.query.get("group_by") == "file":
            batches = self.loads
            self.loads = []
            for row in batches:
                unmanaged = read_count(row.get("files_read_unmanaged"))
                ordinals = row.get("files_read_ordinals")
                if unmanaged and (not ordinals or not valid_ordinals(ordinals)):
                    self.unmanaged_only_reads += unmanaged
                    self.unmanaged_only_dropped += read_count(
                        row.get("files_read_dropped")
                    )
                else:
                    self.loads.append(row)
        self.loads = [utc_row(row) for row in self.loads]
        self.failed = [utc_row(row) for row in self.failed]
        self.mismatches = [utc_row(row) for row in self.mismatches]
        self.read_member_metrics(builder)
        return self

    def read_member_metrics(self, builder):
        members = sorted({trace_key(row) for row in self.loads})
        if members:
            self.spans = [
                utc_row(row)
                for row in read_runtime_statement(
                    self.session,
                    builder.build_usage_spans(members=members),
                    max_rows=FACT_LIMIT,
                )
            ]
            for row in self.spans:
                self.spans_by_trace[trace_key(row)].append(row)
            configs = CustomEvalConfig.objects.filter(
                project_id__in=self.projects, deleted=False
            )
            if self.query.get("_library_evidence"):
                configs = configs.only("id", "project_id", "name")[: CATALOG_LIMIT + 1]
            self.configs = {str(row.pk): row for row in configs}
            if (
                self.query.get("_library_evidence")
                and len(self.configs) > CATALOG_LIMIT
            ):
                raise SkillsHubError(
                    "runtime_read_too_large", "Too many evaluations.", status=503
                )
            if self.configs:
                self.evals = read_runtime_statement(
                    self.session,
                    builder.build_usage_evals(config_ids=self.configs, members=members),
                    max_rows=FACT_LIMIT,
                )
                for row in self.evals:
                    config = self.configs[row["config_id"]]
                    self.evals_by_trace[str(config.project_id), row["trace_id"]].append(
                        row
                    )

    def navigation(self, loads):
        if not hasattr(self, "navigation_versions"):
            ids = {
                str(row.get(field, ""))
                for row in self.loads
                for field in ("context_version_id", "via_context_version_id")
            }
            self.navigation_versions = {
                str(v.pk): v
                for v in HubSkillVersion.objects.filter(
                    skill_id__in=self.contexts, pk__in=uuid_values(ids)
                )
            }
            binding_ids = {str(row.get("binding_id", "")) for row in self.loads} - {""}
            self.navigation_bindings = {
                str(b.pk): b
                for b in HubSkillContextBinding.objects.filter(
                    organization_id=self.scope.organization_id,
                    workspace_id=self.scope.workspace_id,
                    context_id__in=self.contexts,
                    pk__in=uuid_values(binding_ids),
                    retired_at__isnull=True,
                )
            }
        contexts, bindings = {}, {}
        for row in loads:
            version_id = str(
                row.get("via_context_version_id") or row.get("context_version_id") or ""
            )
            version = self.navigation_versions.get(version_id)
            if version is None or (
                row.get("context_id")
                and str(row["context_id"]) != str(version.skill_id)
            ):
                continue
            context_id = str(version.skill_id)
            contexts[version_id] = {
                "id": context_id,
                "name": self.contexts[context_id].name,
                "version_id": version_id,
                "version": version.number,
            }
            binding_id = str(row.get("binding_id", ""))
            binding = self.navigation_bindings.get(binding_id)
            if binding and str(binding.context_id) == context_id:
                bindings[binding_id] = {
                    "id": binding_id,
                    "name": binding.name,
                    "context_id": context_id,
                }
        values = [contexts[key] for key in sorted(contexts)]
        return {
            "contexts": values,
            "context": values[0] if len(values) == 1 else None,
            "bindings": [bindings[key] for key in sorted(bindings)],
            "binding_id": next(iter(bindings)) if len(bindings) == 1 else None,
        }

    def agent(self, key):
        return {
            **agent_identity(
                project_id=key[0],
                project_name=self.projects[key[0]],
                service_name=key[1],
                agent_name=key[2],
            ),
            **self.navigation([row for row in self.loads if agent_key(row) == key]),
        }

    def metrics(self, loads):
        if self.session.deadline.elapsed_ms() >= self.session.deadline.total_ms:
            raise SkillsHubError(
                "runtime_read_budget_exceeded",
                "This took too long. Try a shorter window.",
                status=503,
            )
        cache_key = frozenset((trace_key(row), row["span_id"]) for row in loads)
        if cache_key in self.metrics_cache:
            return self.metrics_cache[cache_key]
        members = {trace_key(row) for row in loads}
        traces = self.spans_by_trace
        versions = {str(row["skill_version_id"]) for row in loads}
        roots, costs, tokens, scope_costs = [], [], [], []
        overhead: list[float] = []
        any_errors = stamped = 0
        load_rows = [row for row in loads if row.get("is_load", True)]
        load_ids = {(trace_key(row), row["span_id"]) for row in load_rows}
        if not self.query.get("_context_comparison"):
            load_rows = list(distinct_loads(load_rows).values())
        for member in members:
            spans = traces[member]
            root = sorted(
                (row for row in spans if not row["parent_span_id"]),
                key=lambda row: (row["start_time"], row["id"]),
            )
            if root:
                roots.append(root[0])
            any_errors += any(row["status"] == "ERROR" for row in spans)
            costs.append(sum(number(row["cost"]) for row in spans))
            tokens.append(sum(int(row["total_tokens"] or 0) for row in spans))
            scoped = [
                row
                for row in spans
                if (
                    row["context_version_id"] in versions
                    if self.query.get("_context_comparison")
                    else versions.intersection(row["skill_version_ids"])
                )
            ]
            stamped += bool(scoped)
            scope_costs.append(sum(number(row["cost"]) for row in scoped))
            overhead.extend(
                number(row["latency_ms"])
                for row in spans
                if (member, row["id"]) in load_ids
            )
        failed = sum(row["status"] == "ERROR" for row in roots)
        coverage = stamped / len(members) if members else None
        # Multiple results/spans in a trace have equal trace weight: mean score,
        # and all results passing for the per-trace pass indicator. No averaging
        # per-agent rates or percentiles is used anywhere in these projections.
        evaluated: defaultdict[
            str, defaultdict[tuple[str, str], list[tuple[float, bool]]]
        ] = defaultdict(lambda: defaultdict(list))
        from tracer.services.clickhouse.eval_expressions import EVAL_TRUTHY_OUTPUTS

        for member, row in (
            (trace_member, eval_row)
            for trace_member in members
            for eval_row in self.evals_by_trace.get(trace_member, ())
        ):
            if row["observation_span_id"] and not any(
                s["id"] == row["observation_span_id"] for s in traces[member]
            ):
                continue
            raw = (
                row["output_float"]
                if row["output_float"] is not None
                else row["output_bool"]
            )
            text = (row["output_str"] or "").lower()
            if raw is None and not text:
                continue
            passed = (
                raw is not None and float(raw) >= 1
            ) or text in EVAL_TRUTHY_OUTPUTS
            score = float(raw) if raw is not None else float(passed)
            if not isfinite(score):
                continue
            evaluated[row["config_id"]][member].append((score, passed))
        evals = []
        for config_id, results in sorted(evaluated.items()):
            evals.append(
                {
                    "config_id": config_id,
                    "name": self.configs[config_id].name or "Evaluation",
                    "mean": mean(
                        [mean([v[0] for v in values]) for values in results.values()]
                    ),
                    "pass_rate": mean(
                        [
                            float(all(v[1] for v in values))
                            for values in results.values()
                        ]
                    ),
                    "evaluated": len(results),
                    "coverage": len(results) / len(members),
                }
            )
        result = {
            "traces": len(members),
            "loads": len(load_rows),
            "incomplete": len(members) - len(roots),
            "failed_requests": {
                "count": failed,
                "rate": failed / len(roots) if roots else None,
                "denominator": len(roots),
            },
            "errors_any_span": any_errors,
            "latency_ms": {
                "p50": quantile([number(row["latency_ms"]) for row in roots], 0.5),
                "p95": quantile([number(row["latency_ms"]) for row in roots], 0.95),
            },
            "cost": {
                "total": sum(costs),
                "per_trace_mean": mean(costs),
                "per_trace_p50": quantile(costs, 0.5),
            },
            "tokens": {
                "total": sum(tokens),
                "per_trace_mean": mean(tokens),
                "per_trace_p50": quantile(tokens, 0.5),
            },
            "in_scope_cost": {"total": sum(scope_costs), "coverage": coverage}
            if coverage is not None and coverage >= 0.5
            else None,
            "cached_share": mean(
                [
                    float(bool(row["cached"]))
                    for row in load_rows
                    if row["cached"] is not None
                ]
            ),
            "load_overhead_ms_p50": quantile(overhead, 0.5),
            "low_sample": len(members) < MIN_TRACES,
            "first_seen": min((row["start_time"] for row in loads), default=None),
            "last_seen": max((row["start_time"] for row in loads), default=None),
            "evals": evals,
        }
        self.metrics_cache[cache_key] = result
        return result

    def consumer_skill_ids(self):
        return (
            [self.resource.pk]
            if self.resource
            else [s.pk for s in self.skills.values()]
        )

    def consumers(self, start=None):
        start = start or self.start
        # Only fetches inside the read window: the diagnosis copy names it.
        # last_at is the newest fetch in its daily bucket, so last_at >= start
        # drops buckets on the start day whose fetches all came before start.
        rows = HubSkillUsageDaily.objects.filter(
            skill_id__in=self.consumer_skill_ids(),
            day__gte=start.astimezone(UTC).date(),
            day__lte=self.end.astimezone(UTC).date(),
            last_at__gte=start,
        )
        # One entry per consumer and channel: the newest bucket carries its
        # current SDK version and tracing mode.
        result, seen = [], set()
        for row in rows.order_by("-last_at", "-id").iterator(chunk_size=100):
            key = (row.consumer_key, row.channel)
            if key in seen:
                continue
            seen.add(key)
            result.append(
                {
                    "label": "",
                    "channel": row.channel,
                    "sdk_version": row.sdk_version,
                    "tracing_mode": row.tracing_mode,
                    "can_record": can_record(
                        row.sdk_version, row.tracing_mode, row.sdk_language
                    ),
                }
            )
            if len(result) == 100:
                break
        return result

    def fetched_ever(self):
        return HubSkillUsageDaily.objects.filter(
            skill_id__in=self.consumer_skill_ids()
        ).exists()

    def links(
        self,
        loads,
        *,
        version_id=None,
        skill_id=None,
        agent=None,
        event_id=None,
        side=None,
    ):
        def item(column, value):
            return {
                "column_id": column,
                "filter_config": {
                    "col_type": "SKILL",
                    "filter_type": "text",
                    "filter_op": "equals",
                    "filter_value": value,
                },
            }

        filters = []
        if version_id:
            filters.extend(
                [
                    item("skill.id", str(self.versions[version_id].skill_id)),
                    item("skill.version_id", version_id),
                    item("skill.digest", self.versions[version_id].digest),
                ]
            )
        elif skill_id:
            filters.append(item("skill.id", skill_id))
        if self.resource and self.resource.kind == "agent_context":
            filters.append(item("skill.context_id", str(self.resource.pk)))
        if self.query.get("context_version_id"):
            filters.append(
                item("skill.context_version_id", str(self.query["context_version_id"]))
            )
        if self.query.get("label"):
            filters.append(item("skill.requested_label", self.query["label"]))
        if agent is None and ("service" in self.query or "agent" in self.query):
            agent = (
                str(self.query["project_id"]),
                self.query.get("service", ""),
                self.query.get("agent", ""),
            )
        if agent:
            filters.extend(
                [item("skill.service", agent[1]), item("skill.agent", agent[2])]
            )
        projects = {str(row["project_id"]) for row in loads}
        project = next(iter(projects)) if len(projects) == 1 else None
        slowest_filters = filters
        if self.query.get("_context_comparison"):
            assert self.resource is not None
            # Only the fallback links keep these filters: per-project cohorts
            # replace them below. A raw fi.context.id filter is not judged by
            # the B7 denylist, so it would match traces whose only stamped
            # span is a denied skill.load. An empty cohort matches nothing.
            latency = (_unix_microseconds(self.start), _unix_microseconds(self.end))
            filters = [cohort_filter(project, ())]
            slowest_filters = [cohort_filter(project, (), latency_window=latency)]
        base = {
            "project_id": project,
            "from": self.start,
            "to": self.end,
            "source": {
                "skill_id": skill_id,
                "context_id": str(self.resource.pk)
                if self.resource and self.resource.kind == "agent_context"
                else None,
                "version_id": version_id,
                "agent_key": agent,
                "event_id": event_id,
                "side": side,
                "metric": "all",
            },
        }
        all_link = {**base, "filters": filters}
        eval_links = {}
        from tracer.services.clickhouse.eval_expressions import EVAL_TRUTHY_OUTPUTS

        members = {trace_key(row) for row in loads}
        for config_id, config in self.configs.items():
            failed_ids = set()
            for row in self.evals:
                if row["config_id"] != config_id:
                    continue
                member = (str(config.project_id), row["trace_id"])
                if member not in members or (
                    row["observation_span_id"]
                    and not any(
                        s["id"] == row["observation_span_id"]
                        for s in self.spans_by_trace[member]
                    )
                ):
                    continue
                score = (
                    row["output_float"]
                    if row["output_float"] is not None
                    else row["output_bool"]
                )
                text = (row["output_str"] or "").lower()
                if score is not None and not isfinite(float(score)):
                    continue
                if (score is not None or text) and not (
                    (score is not None and float(score) >= 1)
                    or text in EVAL_TRUTHY_OUTPUTS
                ):
                    failed_ids.add(row["trace_id"])
            eval_links[config_id] = {
                **base,
                "project_id": str(config.project_id),
                "filters": [cohort_filter(config.project_id, failed_ids)],
                "source": {**base["source"], "metric": f"eval:{config_id}"},
            }
        links = {
            "all": all_link,
            "failed": {
                **base,
                "filters": filters,
                "source": {**base["source"], "metric": "failed_requests"},
            },
            "slowest": {
                **base,
                "filters": slowest_filters,
                "sort": {"column_id": "latency", "direction": "desc"},
                "source": {**base["source"], "metric": "latency_p95"},
            },
        }
        for kind in ("all", "failed", "slowest"):
            options = []
            for project_id in sorted(projects):
                selected = [
                    row for row in loads if str(row["project_id"]) == project_id
                ]
                ids = {row["trace_id"] for row in selected}
                if kind == "failed":
                    ids = {
                        trace_id
                        for trace_id in ids
                        if self.root_failed(project_id, trace_id)
                    }
                window = (
                    (_unix_microseconds(self.start), _unix_microseconds(self.end))
                    if kind == "slowest"
                    else None
                )
                link = {
                    **links[kind],
                    "project_id": project_id,
                    "filters": [cohort_filter(project_id, ids, latency_window=window)],
                }
                metrics = self.metrics(selected)
                options.append(
                    {
                        "projectId": project_id,
                        "projectName": self.projects[project_id],
                        "traces": metrics["traces"],
                        "failedRequests": metrics["failed_requests"],
                        "link": link,
                    }
                )
            if options:
                links[kind] = (
                    options[0]["link"]
                    if len(options) == 1
                    else {**links[kind], "projects": options}
                )
        return {"project_id": project, **links, "eval_failed": eval_links}

    def root_failed(self, project, trace_id):
        roots = sorted(
            (
                row
                for row in self.spans_by_trace[(project, trace_id)]
                if not row["parent_span_id"]
            ),
            key=lambda row: (row["start_time"], row["id"]),
        )
        return bool(roots and roots[0]["status"] == "ERROR")

    def metric_links(
        self, loads, *, event_id=None, side=None, version_id=None, agent=None
    ):
        skill_id = (
            str(self.resource.pk)
            if self.resource and self.resource.kind == "skill"
            else None
        )
        links = self.links(
            loads,
            version_id=version_id,
            skill_id=skill_id,
            agent=agent,
            event_id=event_id,
            side=side,
        )
        projects = sorted({str(row["project_id"]) for row in loads})

        def project_link(link, project):
            # Every link is already exact, including large/multi-project sets.
            return next(
                (
                    option["link"]
                    for option in link.get("projects", [])
                    if option["projectId"] == project
                ),
                link,
            )

        result = {}
        for metric, kind in (
            ("traces", "all"),
            ("failed_requests", "failed"),
            ("latency_p95", "slowest"),
            ("cost_per_trace", "all"),
        ):
            options = []
            for project in projects:
                link = project_link(links[kind], project)
                link = {**link, "source": {**link["source"], "metric": metric}}
                metrics = self.metrics(
                    [row for row in loads if str(row["project_id"]) == project]
                )
                options.append(
                    {
                        "projectId": project,
                        "projectName": self.projects[project],
                        "traces": metrics["traces"],
                        "failedRequests": metrics["failed_requests"],
                        "link": link,
                    }
                )
            if options:
                result[metric] = (
                    options[0]["link"]
                    if len(options) == 1
                    else {**links[kind], "projects": options}
                )
        result.update(
            {
                f"eval:{config_id}": link
                for config_id, link in links["eval_failed"].items()
            }
        )
        return result

    def row(
        self, loads, *, version_id=None, skill_id=None, agent=None, context_id=None
    ):
        metrics = self.metrics(loads)
        logical = (
            loads
            if self.query.get("_context_comparison")
            else distinct_loads(loads).values()
        )
        version = self.versions.get(version_id)
        skill = version.skill if version else self.skills.get(skill_id)
        return {
            **metrics,
            "skill_id": str(skill.pk) if skill else None,
            "name": skill.name if skill else None,
            "version_id": version_id,
            "version": version.number if version else None,
            "labels_now": sorted(label.name for label in version.labels.all())
            if version
            else [],
            "requested_labels": dict(
                Counter(
                    row["requested_label"] for row in logical if row["requested_label"]
                )
            ),
            "requested_versions": dict(
                Counter(
                    str(row["requested_version"])
                    for row in logical
                    if row["requested_version"]
                )
            ),
            "digest_status": "verified",
            "agent": self.agent(agent) if agent else None,
            "context": {"id": context_id, "name": self.contexts[context_id].name}
            if context_id in self.contexts
            else None,
            "projects": [
                {
                    "project_id": key,
                    "project_name": self.projects[key],
                    **self.metrics(
                        [row for row in loads if str(row["project_id"]) == key]
                    ),
                }
                for key in sorted({str(row["project_id"]) for row in loads})
            ],
            "links": self.links(
                loads,
                version_id=version_id,
                skill_id=str(skill.pk) if skill else None,
                agent=agent,
            ),
        }


def file_groups(facts, groups):
    """Group loads by each published file read, keyed (version id, ordinal).

    Names are mapped from the stored versions only. A load counts once per
    file it read. The summary carries counts, never an emitter value.
    """
    entries = sum(len(load.get("files_read_ordinals") or ()) for load in facts.loads)
    if entries > FILE_ENTRY_LIMIT:
        raise SkillsHubError(
            "runtime_read_too_large",
            "Choose a version to narrow this read.",
            status=503,
        )
    loaded = {str(load["skill_version_id"]) for load in facts.loads}
    index = version_file_index(
        facts.versions[key] for key in sorted(loaded & facts.versions.keys())
    )
    summary = {
        "loads_with_evidence": 0,
        "unmanaged_reads": facts.unmanaged_only_reads,
        "dropped_reads": facts.unmanaged_only_dropped,
        "unmatched_entries": 0,
        "malformed_loads": 0,
    }
    logical = distinct_loads(facts.loads)
    file_times: dict[tuple[Any, ...], dict[str, tuple[Any, Any]]] = {}
    seen_files: defaultdict[tuple[Any, ...], set[Any]] = defaultdict(set)
    with_evidence, malformed = set(), set()
    for load in facts.loads:
        key = load_key(load)
        evidence = map_load_files(load, index)
        summary["unmanaged_reads"] += evidence.unmanaged
        summary["dropped_reads"] += evidence.dropped
        seen = seen_files[key]
        for ordinal in evidence.ordinals:
            file_key = key[1], ordinal
            when = load["start_time"]
            project_times = file_times.setdefault(file_key, {})
            project = str(load["project_id"])
            first, last = project_times.get(project, (when, when))
            project_times[project] = min(first, when), max(last, when)
            if ordinal not in seen:
                groups[file_key].append(logical[key])
        if evidence.has_evidence:
            with_evidence.add(key)
        if evidence.malformed:
            malformed.add(key)
        else:
            reported = set(load.get("files_read_ordinals", ()))
            summary["unmatched_entries"] += len(
                reported - seen - set(evidence.ordinals)
            )
            seen.update(reported)
    summary["loads_with_evidence"] = len(with_evidence)
    summary["malformed_loads"] = len(malformed)
    return index, summary, file_times


def page_rows(rows, *, principal, query, projection, pin=None):
    identity = query_identity(principal=principal, query=query, projection=projection)
    after = cursor_after(query=query, identity=identity)
    if after is not None:
        rows = [row for row in rows if row["page_key"] > after]
    page = rows[: query["limit"]]
    cursor = (
        next_cursor(identity=identity, after=page[-1]["page_key"], pin=pin)
        if len(rows) > len(page)
        else None
    )
    return [
        {key: value for key, value in row.items() if key != "page_key"} for row in page
    ], cursor


def library_evidence_ids(
    *,
    principal,
    workspace,
    candidate_ids,
    as_of,
    no_runtime_load_days=None,
    regressed=False,
    label="",
):
    """Resolve exact runtime membership before list pagination, under one deadline."""
    if (
        principal is None
        or workspace is None
        or principal.scope.workspace_id != workspace.pk
        or principal.scope.organization_id != workspace.organization_id
    ):
        raise SkillsHubError(
            "access_revoked", "A matching workspace is required.", status=403
        )
    require_scope_access(principal=principal, write=False)
    if no_runtime_load_days is not None and (
        type(no_runtime_load_days) is not int or not 1 <= no_runtime_load_days <= 30
    ):
        raise SkillsHubError("invalid_selector", "Choose 1–30 days.", status=400)
    ids = list(candidate_ids[: CATALOG_LIMIT + 1])
    if not ids:
        return set()
    if len(ids) > CATALOG_LIMIT:
        raise SkillsHubError("runtime_read_too_large", "Narrow the search.", status=503)
    facts = RuntimeFacts(
        principal=principal,
        workspace=workspace,
        query={"skill_ids": ids, "_library_evidence": True},
        session=RuntimeReadSession(
            V2AnalyticsQueryService(), deadline=ReadDeadline.start(3000)
        ),
    )
    if facts.truncated:
        raise SkillsHubError(
            "runtime_read_too_large", "Too many readable projects.", status=503
        )
    if not facts.projects or not facts.versions:
        return set()
    identities = {
        (str(v.skill_id), str(v.pk), v.digest) for v in facts.versions.values()
    }
    matched = {skill_id for skill_id, _, _ in identities} & {
        key for key, skill in facts.skills.items() if skill.latest_version_number > 0
    }
    if no_runtime_load_days is not None:
        start = as_of - timedelta(days=no_runtime_load_days)
        matched &= _recording_capable_skills(matched, start, as_of)
        if matched:
            builder = SkillRuntimeQueryBuilder(
                project_ids=facts.projects, start=start, end=as_of
            )
            # Paged existence read: any number of loads stays within the budget.
            loaded = read_runtime_statement(
                facts.session,
                builder.build_library_loaded(
                    verified_identities=sorted(
                        item for item in identities if item[0] in matched
                    )
                ),
                max_rows=CATALOG_LIMIT,
            )
            matched.difference_update(str(row["skill_id"]) for row in loaded)
    if matched and regressed:
        matched &= _regressed_skills(facts, matched, as_of, label)
    return matched


def _recording_capable_skills(candidates, start, end):
    consumers = list(
        HubSkillUsageDaily.objects.filter(
            skill_id__in=candidates,
            version__skill_id=F("skill_id"),
            day__gte=start.astimezone(UTC).date(),
            day__lte=end.astimezone(UTC).date(),
            last_at__gte=start,
            last_at__lt=end,
        )
        .order_by("skill_id", "consumer_key", "channel", "-last_at", "-id")
        .distinct("skill_id", "consumer_key", "channel")
        .values_list("skill_id", "sdk_version", "tracing_mode", "sdk_language")[
            : FACT_LIMIT + 1
        ]
    )
    if len(consumers) > FACT_LIMIT:
        raise SkillsHubError(
            "runtime_read_too_large", "Too many consumers.", status=503
        )
    return {str(pk) for pk, sdk, mode, lang in consumers if can_record(sdk, mode, lang)}


def _regressed_skills(facts, candidates, as_of, label):
    events = HubSkillLabelEvent.objects.filter(
        skill_id__in=candidates, created_at__lte=as_of
    )
    if label and label != "latest":
        events = events.filter(label=label)
    previous = HubSkillLabelEvent.objects.filter(
        skill_id=OuterRef("skill_id"),
        label=OuterRef("label"),
        created_at__lt=OuterRef("created_at"),
    ).order_by("-created_at", "-id")
    latest = (
        events.only(
            "id", "skill_id", "label", "created_at", "from_version", "to_version"
        )
        .annotate(previous_at=Subquery(previous.values("created_at")[:1]))
        .order_by("skill_id", "-created_at", "-id")
        .distinct("skill_id")
    )
    versions = {
        (v.skill_id, v.number): (str(v.skill_id), str(v.pk), v.digest)
        for v in facts.versions.values()
    }
    moves, bounds = {}, []
    for event in latest:
        old = versions.get((event.skill_id, event.from_version))
        new = versions.get((event.skill_id, event.to_version))
        if old is None or new is None:
            continue
        windows = move_windows(
            moved_at=event.created_at,
            now=as_of,
            window=timedelta(days=1),
            previous_move_at=event.previous_at,
        )
        moves[str(event.skill_id)] = (windows, old[1], new[1])
        for identity, interval in ((old, windows["before"]), (new, windows["after"])):
            if interval["from"] < interval["to"]:
                bounds.append((identity, interval["from"], interval["to"]))
    if not bounds:
        return set()
    builder = SkillRuntimeQueryBuilder(
        project_ids=facts.projects,
        start=min(b[1] for b in bounds),
        end=max(b[2] for b in bounds),
    )
    statement = builder.build_usage_loads(
        identities=[b[0] for b in bounds],
        skill_names=[],
        identity_windows=[
            (identity, _unix_microseconds(start), _unix_microseconds(end))
            for identity, start, end in bounds
        ],
    )
    facts.loads = [
        utc_row(row)
        for row in read_runtime_statement(facts.session, statement, max_rows=FACT_LIMIT)
    ]
    facts.read_member_metrics(builder)
    by_skill = defaultdict(list)
    for row in facts.loads:
        by_skill[str(row["skill_id"])].append(row)
    result = set()
    for skill_id, rows in by_skill.items():
        windows, old_id, new_id = moves[skill_id]
        _, _, verdict = comparison_projection(
            facts,
            facts,
            rows,
            rows,
            windows=windows,
            moved=True,
            version_field="skill_version_id",
            old_id=old_id,
            new_id=new_id,
        )
        if verdict["verdict"] in {"worse", "worse_so_far"}:
            result.add(skill_id)
    return result


def usage(*, principal, workspace, query):
    if principal.agent and ("service" in query) != ("agent" in query):
        # The missing one was read as empty: no rows, as if nobody loaded the skill.
        raise SkillsHubError(
            "invalid_runtime_query",
            "Send service and agent together. Both are in rows[].agent.key "
            "(project, service, agent) of a group_by=agent read; send an empty "
            "text for one that is empty there.",
            status=400,
        )
    # Validate the cursor before any CH work.
    cursor_after(
        query=query,
        identity=query_identity(principal=principal, query=query, projection="usage"),
    )
    library = query["group_by"] == "skill" and query["to"] - query["from"] == timedelta(
        days=7
    )
    facts = RuntimeFacts(principal=principal, workspace=workspace, query=query).read(
        query["from"] - timedelta(days=2) if library else query["from"], query["to"]
    )
    comparison_start = facts.start
    comparison_by_skill = defaultdict(list)
    if query["group_by"] == "skill":
        for load in facts.loads:
            comparison_by_skill[str(load["skill_id"])].append(load)
    if library:
        facts.start = query["from"]
        facts.loads = [row for row in facts.loads if row["start_time"] >= facts.start]
        facts.failed = [row for row in facts.failed if row["start_time"] >= facts.start]
        facts.mismatches = [
            row for row in facts.mismatches if row["start_time"] >= facts.start
        ]
    groups: defaultdict[tuple[str, ...], list[Any]] = defaultdict(list)
    group_by = query["group_by"]
    file_index, file_times, files_read = {}, {}, None
    if group_by == "file":
        # One group per published file read; a load can be in several.
        file_index, files_read, file_times = file_groups(facts, groups)
    loads_by_key = [] if group_by == "file" else facts.loads
    for load in loads_by_key:
        key: tuple[str, ...] = (
            (str(load["skill_id"]),)
            if group_by == "skill"
            else (str(load["skill_version_id"]),)
        )
        if group_by == "agent":
            key = (str(load["skill_version_id"]), *agent_key(load))
        elif group_by == "context":
            key = (str(load["context_id"]),)
            if key[0] not in facts.contexts:
                continue
        groups[key].append(load)
    fetches = defaultdict(list)
    if group_by == "skill":
        for skill_key in facts.skills:
            groups.setdefault((skill_key,), [])
        for bucket in HubSkillUsageDaily.objects.filter(
            skill_id__in=facts.skills,
            day__gte=(facts.end - timedelta(days=7)).date(),
            day__lte=facts.end.date(),
        ):
            fetches[str(bucket.skill_id)].append(
                can_record(bucket.sdk_version, bucket.tracing_mode, bucket.sdk_language)
            )
    events: dict[str, HubSkillLabelEvent] = {}
    previous_events: dict[str, HubSkillLabelEvent] = {}
    if group_by == "skill":
        for move_event in HubSkillLabelEvent.objects.filter(
            skill_id__in=facts.skills,
            label="production",
            created_at__gte=comparison_start,
            created_at__lte=facts.end,
        ).order_by("-created_at", "-id"):
            event_key = str(move_event.skill_id)
            if event_key in events:
                previous_events.setdefault(event_key, move_event)
            else:
                events[event_key] = move_event
    rows = []
    for key, loads in groups.items():
        row = facts.row(
            loads,
            skill_id=key[0] if group_by == "skill" else None,
            version_id=key[0] if group_by in {"version", "agent", "file"} else None,
            agent=key[1:] if group_by == "agent" else None,
            context_id=key[0] if group_by == "context" else None,
        )
        row["page_key"] = f"{FACT_LIMIT - row['traces']:05d}:" + json.dumps(
            key, separators=(",", ":")
        )
        if group_by == "file":
            # The name comes from the stored version, never from telemetry.
            row["file"] = {"ordinal": key[1], "path": file_index[key[0]][key[1]]}
            times = file_times[key]
            row["first_seen"] = min(first for first, _ in times.values())
            row["last_seen"] = max(last for _, last in times.values())
            for project_row in row["projects"]:
                project_row["first_seen"], project_row["last_seen"] = times[
                    project_row["project_id"]
                ]
        if group_by == "version":
            agents = defaultdict(list)
            for load in loads:
                agents[agent_key(load)].append(load)
            row["agent_rows"] = [
                facts.row(values, version_id=key[0], agent=agent)
                for agent, values in sorted(agents.items())
            ]
        if group_by == "skill":
            capable = bool(loads) or any(fetches[key[0]])
            move = None
            event = events.get(key[0])
            if event:
                previous = previous_events.get(key[0])
                windows = move_windows(
                    moved_at=event.created_at,
                    now=facts.end,
                    window=timedelta(days=1),
                    previous_move_at=previous.created_at
                    if previous and previous.created_at < event.created_at
                    else None,
                )
                version_ids = {
                    v.number: str(v.pk)
                    for v in facts.versions.values()
                    if str(v.skill_id) == key[0]
                }
                # Only loads of the moved-to version count on the after side.
                member_rows = comparison_by_skill[key[0]]
                _, _, verdict = comparison_projection(
                    facts,
                    facts,
                    member_rows,
                    member_rows,
                    windows=windows,
                    moved=True,
                    version_field="skill_version_id",
                    old_id=version_ids.get(event.from_version),
                    new_id=version_ids.get(event.to_version),
                )
                # A narrower query cannot certify a completed before-window.
                if (
                    comparison_start > windows["before"]["from"]
                    or facts.end < windows["after"]["to"]
                ):
                    verdict = {
                        "verdict": "not_enough_data"
                        if windows["complete"]
                        else "watching",
                        "trigger": None,
                    }
                if facts.end <= windows["ends_at"] + timedelta(days=7):
                    move = {
                        "event_id": str(event.pk),
                        "to_version": event.to_version,
                        "verdict": verdict["verdict"],
                        "metric": (verdict["trigger"] or {}).get("metric"),
                        "window_ends_at": windows["ends_at"],
                    }
            row["runtime"] = {
                "loads": row["loads"],
                "loaded_7d": row["traces"]
                if capable and facts.end - facts.start == timedelta(days=7)
                else None,
                "agents": len({agent_key(load) for load in loads}),
                "can_record": capable,
                "move": move,
                "regression": move["verdict"] in {"worse", "worse_so_far"}
                if move
                else False,
            }
        rows.append(row)
    rows.sort(key=lambda row: row["page_key"])
    rows, cursor = page_rows(rows, principal=principal, query=query, projection="usage")
    summary = {
        **facts.metrics(facts.loads),
        "agents": len({agent_key(row) for row in facts.loads}),
        "projects": len({str(row["project_id"]) for row in facts.loads}),
        "same_agent_compare": None,
    }
    if files_read is not None:
        summary["files_read"] = files_read
    if facts.resource and facts.resource.kind == "skill":
        loaded_versions = sorted(
            {str(row["skill_version_id"]) for row in facts.loads},
            key=lambda key: facts.versions[key].number,
            reverse=True,
        )
        if len(loaded_versions) >= 2:
            a_id, b_id = loaded_versions[:2]
            cohorts = [
                [row for row in facts.loads if str(row["skill_version_id"]) == key]
                for key in (a_id, b_id)
            ]
            common = {agent_key(row) for row in cohorts[0]} & {
                agent_key(row) for row in cohorts[1]
            }
            a, b = [
                facts.metrics([row for row in values if agent_key(row) in common])
                for values in cohorts
            ]
            if (
                common
                and not a["low_sample"]
                and not b["low_sample"]
                and a["failed_requests"]["rate"] is not None
                and b["failed_requests"]["rate"] is not None
            ):
                summary["same_agent_compare"] = {
                    "version_a": facts.versions[a_id].number,
                    "version_b": facts.versions[b_id].number,
                    "agents": len(common),
                    "metric": "failed_requests",
                    "a": a["failed_requests"]["rate"],
                    "b": b["failed_requests"]["rate"],
                }
    consumers = facts.consumers()
    diagnosis = runtime_diagnosis(
        has_projects=bool(facts.projects),
        readable_projects=len(facts.projects),
        consumers=consumers,
        loads=summary["loads"],
        # No fetch in this window is not the same as never fetched.
        fetched_ever=not consumers and facts.fetched_ever(),
    )
    result = {
        "rows": rows,
        "summary": summary,
        "coverage": {
            "projects_scanned": len(facts.projects),
            "projects_with_loads": summary["projects"],
            "unreadable_projects": 0,
            "instrumented": bool(facts.loads) or diagnosis["can_record"],
        },
        "diagnosis": diagnosis,
        "failed_loads": {
            "total": len(facts.failed),
            "by_error_type": dict(Counter(row["error_type"] for row in facts.failed)),
            "links": {},
        },
        "mismatch": {
            "loads": len({load_key(row) for row in facts.mismatches}),
            "traces": len({trace_key(row) for row in facts.mismatches}),
            "links": {},
        }
        if facts.mismatches
        else None,
        "move": None,
        "next_cursor": cursor,
        "totals_note": TOTALS_NOTE,
        "truncated": facts.truncated,
    }
    if facts.mismatches:
        options = []
        for project_id in sorted({str(row["project_id"]) for row in facts.mismatches}):
            members = {
                row["trace_id"]
                for row in facts.mismatches
                if str(row["project_id"]) == project_id
            }
            link = {
                "project_id": project_id,
                "from": facts.start,
                "to": facts.end,
                "filters": [cohort_filter(project_id, members)],
                "source": {
                    "skill_id": str(facts.resource.pk)
                    if facts.resource and facts.resource.kind == "skill"
                    else None,
                    "context_id": str(facts.resource.pk)
                    if facts.resource and facts.resource.kind == "agent_context"
                    else None,
                    "metric": "contents_mismatch",
                },
            }
            options.append(
                {
                    "project_id": project_id,
                    "project_name": facts.projects[project_id],
                    "traces": len(members),
                    "link": link,
                }
            )
        result["mismatch"]["projects"] = options
        result["mismatch"]["links"] = {
            "all": options[0]["link"]
            if len(options) == 1
            else {**options[0]["link"], "project_id": None}
        }
    for project_id in sorted({str(row["project_id"]) for row in facts.failed}):
        failed_rows = [
            row for row in facts.failed if str(row["project_id"]) == project_id
        ]
        base = {
            "project_id": project_id,
            "from": facts.start,
            "to": facts.end,
            "filters": [
                cohort_filter(project_id, {row["trace_id"] for row in failed_rows})
            ],
            "source": {
                "skill_id": str(facts.resource.pk)
                if facts.resource and facts.resource.kind == "skill"
                else None,
                "context_id": str(facts.resource.pk)
                if facts.resource and facts.resource.kind == "agent_context"
                else None,
                "metric": "failed_loads",
            },
        }
        names = sorted({row["skill_name"] for row in failed_rows})
        base["filters"] = [
            *base["filters"],
            {
                "column_id": "skill.name",
                "filter_config": {
                    "col_type": "SKILL",
                    "filter_type": "text",
                    "filter_op": "in",
                    "filter_value": names,
                },
            },
            {
                "column_id": "skill.load_result",
                "filter_config": {
                    "col_type": "SKILL",
                    "filter_type": "text",
                    "filter_op": "equals",
                    "filter_value": "failed",
                },
            },
        ]
        result["failed_loads"]["links"][project_id] = {"all": base}
    if facts.resource:
        event = (
            facts.resource.label_events.filter(label="production")
            .order_by("-created_at", "-id")
            .first()
        )
        if event:
            result["move"] = {
                "event_id": str(event.pk),
                "label": event.label,
                "from_version": event.from_version,
                "to_version": event.to_version,
            }
    if "service" in query or "agent" in query:
        result["agent"] = facts.agent(
            (str(query["project_id"]), query.get("service", ""), query.get("agent", ""))
        )
        result["contexts"] = result["agent"]["contexts"]
    if facts.resource and facts.resource.kind == "agent_context":
        dependencies = scoped_dependencies(
            principal, [facts.context_version] if facts.context_version else []
        )
        linked = {str(row.child_skill_id): row for row in dependencies}
        summary_loads = facts.loads
        # links_summary is always the last 7 days, fetches included.
        summary_can_record = diagnosis["can_record"]
        if facts.end - facts.start != timedelta(days=7):
            summary_can_record = any(
                row["can_record"]
                for row in facts.consumers(facts.end - timedelta(days=7))
            )
        if facts.projects and facts.end - facts.start != timedelta(days=7):
            builder = SkillRuntimeQueryBuilder(
                project_ids=facts.projects,
                start=facts.end - timedelta(days=7),
                end=facts.end,
            )
            summary_loads = read_runtime_statement(
                facts.session,
                builder.build_usage_loads(
                    identities=[
                        (str(v.skill_id), str(v.pk), v.digest)
                        for v in facts.versions.values()
                    ],
                    skill_names=[s.name for s in facts.skills.values()],
                    context_id=facts.resource.pk,
                    label=query.get("label"),
                    agent=(
                        str(query["project_id"]),
                        query.get("service", ""),
                        query.get("agent", ""),
                    )
                    if "service" in query or "agent" in query
                    else None,
                ),
                max_rows=FACT_LIMIT,
            )
            if query.get("context_version_id"):
                summary_loads = [
                    row
                    for row in summary_loads
                    if str(row["context_version_id"])
                    == str(query["context_version_id"])
                ]
        result["links_summary"] = [
            {
                "skill_id": key,
                "linked_version": dependency.child_version.number,
                "traces_7d": len(
                    {
                        trace_key(row)
                        for row in summary_loads
                        if str(row["skill_id"]) == key
                    }
                ),
                "loaded_versions": sorted(
                    {
                        facts.versions[str(row["skill_version_id"])].number
                        for row in summary_loads
                        if str(row["skill_id"]) == key
                    }
                ),
                "can_record": bool(summary_loads) or summary_can_record,
            }
            for key, dependency in linked.items()
        ]
        loaded_version_ids = {str(row["skill_version_id"]) for row in facts.loads}
        linked_versions = {str(row.child_version_id) for row in linked.values()}
        result["linked_not_loaded"] = [
            {
                "skill_id": key,
                "name": row.child_skill.name,
                "version_id": str(row.child_version_id),
                "version": row.child_version.number,
            }
            for key, row in linked.items()
            if str(row.child_version_id) not in loaded_version_ids
        ]
        result["loaded_not_linked"] = [
            facts.row(
                [
                    row
                    for row in facts.loads
                    if str(row["skill_version_id"]) == version_id
                ],
                version_id=version_id,
            )
            for version_id in sorted(loaded_version_ids - linked_versions)
        ]
        for row in result["rows"]:
            row["linked"] = row["version_id"] in linked_versions
    if query["projection"] == "series":
        result["series"] = []
        step = timedelta(hours=1) if query["bucket"] == "hour" else timedelta(days=1)
        for version_id in sorted({str(row["skill_version_id"]) for row in facts.loads}):
            points, start = [], facts.start
            while start < facts.end:
                metrics = facts.metrics(
                    [
                        row
                        for row in facts.loads
                        if str(row["skill_version_id"]) == version_id
                        and start <= row["start_time"] < start + step
                    ]
                )
                value = metric_value(metrics, query["metric"])
                if value is not None:
                    points.append(
                        {
                            "t": start,
                            "value": value,
                            "traces": metrics["traces"],
                            "low_sample": metrics["low_sample"],
                        }
                    )
                start += step
            result["series"].append(
                {
                    "version_id": version_id,
                    "version": facts.versions[version_id].number,
                    "points": points,
                }
            )
        result["markers"] = (
            [
                {
                    "event_id": str(event.pk),
                    "label": event.label,
                    "t": event.created_at,
                    "from_version": event.from_version,
                    "to_version": event.to_version,
                }
                for event in facts.resource.label_events.filter(
                    created_at__gte=facts.start, created_at__lt=facts.end
                ).order_by("created_at")[:200]
            ]
            if facts.resource
            else []
        )
    return result


def scoped_dependencies(principal, versions):
    return HubSkillContextDependency.objects.filter(
        organization_id=principal.scope.organization_id,
        workspace_id=principal.scope.workspace_id,
        parent_version__in=versions,
        child_skill__in=resources_for_scope(scope=principal.scope, kind="skill"),
    ).select_related("child_skill", "child_version")


def metric_value(metrics, name):
    if name.startswith("eval:"):
        return next(
            (
                row["pass_rate"]
                for row in metrics["evals"]
                if row["config_id"] == name[5:]
            ),
            None,
        )
    return {
        "traces": metrics["traces"],
        "failed_requests": metrics["failed_requests"]["rate"],
        "latency_p95": metrics["latency_ms"]["p95"],
        "cost_per_trace": metrics["cost"]["per_trace_mean"],
    }[name]


def compare_metrics(before, after):
    low = min(before["traces"], after["traces"]) < MIN_TRACES
    result = []
    for name in ("failed_requests", "latency_p95", "cost_per_trace", "traces"):
        a, b = metric_value(before, name), metric_value(after, name)
        delta = None
        if not low and a is not None and b is not None:
            # Rates render as percentage points; latency/cost/count render as
            # relative percentages. A zero baseline has no finite relative delta.
            delta = b - a if name == "failed_requests" else (b - a) / a if a else None
        result.append(
            {
                "metric": name,
                "before": a,
                "after": b,
                "delta": delta,
                "low_sample": low,
                "before_traces": before["traces"],
                "after_traces": after["traces"],
                "before_count": before["failed_requests"]["count"]
                if name == "failed_requests"
                else None,
                "after_count": after["failed_requests"]["count"]
                if name == "failed_requests"
                else None,
                "before_denominator": before["failed_requests"]["denominator"]
                if name == "failed_requests"
                else before["traces"],
                "after_denominator": after["failed_requests"]["denominator"]
                if name == "failed_requests"
                else after["traces"],
            }
        )
    old, new = (
        {row["config_id"]: row for row in metrics["evals"]}
        for metrics in (before, after)
    )
    for key in sorted(old.keys() | new.keys()):
        a, b = old.get(key), new.get(key)
        present = b if b is not None else old[key]
        delta = (
            b["pass_rate"] - a["pass_rate"]
            if not low
            and a is not None
            and b is not None
            and min(a["evaluated"], b["evaluated"]) >= MIN_EVALUATED
            else None
        )
        result.append(
            {
                "metric": f"eval:{key}",
                "name": present["name"],
                "before": a["pass_rate"] if a else None,
                "after": b["pass_rate"] if b else None,
                "delta": delta,
                "low_sample": delta is None,
                "before_traces": before["traces"],
                "after_traces": after["traces"],
                "before_coverage": a["coverage"] if a else 0,
                "after_coverage": b["coverage"] if b else 0,
            }
        )
    return result


def comparison_snapshots(links, *, event, window):
    """Keep the switch on this cohort/window, not a fresh pooled comparison.

    Each URL carries two bounded handles, not trace IDs or nested snapshots.
    Project menus receive a pair for their selected project only.
    """
    if event is None:
        return
    for metric in links["before"].keys() & links["after"].keys():
        sides = {}
        for side in ("before", "after"):
            link = links[side][metric]
            sides[side] = (
                {
                    option["projectId"]: option["link"]
                    for option in link.get("projects", [])
                }
                if link.get("projects")
                else {link["project_id"]: link}
            )
        for project in sides["before"].keys() & sides["after"].keys():
            pair = {}
            for side in ("before", "after"):
                link = sides[side][project]
                pair[side] = {
                    metric: {
                        **link,
                        "source": {
                            **{
                                key: value
                                for key, value in link["source"].items()
                                if key != "snapshot"
                            },
                            "metric": metric,
                            "window": window,
                        },
                    }
                }
            snapshot = {
                "label": event.label,
                "from_version": event.from_version,
                "to_version": event.to_version,
                "links": pair,
            }
            for side in ("before", "after"):
                sides[side][project]["source"] = {
                    **pair[side][metric]["source"],
                    "snapshot": snapshot,
                }


def comparison_projection(
    before, after, old_rows, new_rows, *, windows, version_field, moved, old_id, new_id
):
    """Same-agent verdict for the selected identities and half-open event windows."""

    def side(rows, facts, interval, version_id):
        loads = [
            row
            for row in rows
            if interval["from"] <= row["start_time"] < interval["to"]
            and (not moved or str(row[version_field]) == version_id)
        ]
        agents = defaultdict(list)
        for row in loads:
            agents[agent_key(row)].append(row)
        metrics = {key: facts.metrics(items) for key, items in agents.items()}
        return loads, agents, metrics

    old = side(old_rows, before, windows["before"], old_id)
    new = side(new_rows, after, windows["after"], new_id)
    return old, new, regression_verdict(old[2], new[2], complete=windows["complete"])


def label_move_windows(*, events, event, now, window_hours):
    """Windows around one move; `events` are the same label's moves up to now."""
    previous = (
        events.filter(created_at__lt=event.created_at).order_by("-created_at").first()
        if event
        else None
    )
    return move_windows(
        moved_at=event.created_at if event else now,
        now=now,
        window=timedelta(hours=window_hours),
        previous_move_at=previous.created_at if previous else None,
    )


@dataclass
class MoveCohorts:
    old_id: str | None
    new_id: str | None
    version_field: str
    old_loads: list
    new_loads: list
    before_agents: dict
    after_agents: dict
    moved_agents: dict
    common: set
    old_metrics: dict
    new_metrics: dict
    verdict: dict
    pooled_before: dict
    pooled_after: dict


def move_cohorts(before, after, *, event, resource, complete):
    """Split read facts into the moved-from and moved-to cohorts and judge them.

    Shared by the comparison projection and the scheduled consequence job, so
    both apply the one verdict rule to the same cohorts.
    """
    versions = {row.number: str(row.pk) for row in resource.versions.all()}
    old_id = (
        versions.get(event.from_version)
        if event and event.from_version is not None
        else None
    )
    new_id = (
        versions.get(event.to_version)
        if event and event.to_version is not None
        else None
    )
    version_field = (
        "context_version_id" if resource.kind == "agent_context" else "skill_version_id"
    )
    # The verdict compares the moved-to version only, inside each side's
    # half-open read window: the same projection the library usage verdict uses.
    (
        (old_loads, before_agents, old_metrics),
        (new_loads, moved_agents, new_metrics),
        verdict,
    ) = comparison_projection(
        before,
        after,
        before.loads,
        after.loads,
        windows={
            "before": {"from": before.start, "to": before.end},
            "after": {"from": after.start, "to": after.end},
            "complete": complete,
        },
        moved=event is not None,
        version_field=version_field,
        old_id=old_id,
        new_id=new_id,
    )
    # All-version after loads stay in after_agents for adoption and old-load
    # navigation.
    after_agents = defaultdict(list)
    for row in after.loads:
        after_agents[agent_key(row)].append(row)
    common = before_agents.keys() & moved_agents.keys()
    pooled_before = before.metrics(
        [row for row in old_loads if agent_key(row) in common]
    )
    pooled_after = after.metrics([row for row in new_loads if agent_key(row) in common])
    return MoveCohorts(
        old_id=old_id,
        new_id=new_id,
        version_field=version_field,
        old_loads=old_loads,
        new_loads=new_loads,
        before_agents=before_agents,
        after_agents=after_agents,
        moved_agents=moved_agents,
        common=common,
        old_metrics=old_metrics,
        new_metrics=new_metrics,
        verdict=verdict,
        pooled_before=pooled_before,
        pooled_after=pooled_after,
    )


# One tick reads at most this many batches of MAX_PROJECTS projects per move.
CONSEQUENCE_PROJECT_BATCHES = 20


def move_consequence_verdict(
    *,
    scope,
    workspace,
    resource,
    event,
    now,
    window_hours,
    deadline=None,
    after_project=None,
    counts=None,
):
    """Judge one label move for the scheduled job, without a request principal.

    `resource` must already be the skill loaded for `scope`; RuntimeFacts
    rechecks that. Projects are read in id order, MAX_PROJECTS at a time, up to
    CONSEQUENCE_PROJECT_BATCHES batches per call. A scan that needs more calls
    resumes after `after_project`, the last project an earlier call read, and
    adds to that call's `counts`; the caller pins `now` to the scan's first
    call, so every call reads the same evidence window. Agents are keyed by
    project, so batches never share an agent and their counts add up. The
    counts keep metric names and agent numbers only, never a project, service
    or agent identity.

    `finished` is false while projects after the returned `after_project` are
    still unread (the batch cap or the `deadline`, a time.monotonic() value,
    stopped this call). Read failures propagate as SkillsHubError (503) so the
    job can back off; no verdict is invented for a failed read.
    """
    events = resource.label_events.filter(label=event.label, created_at__lte=now)
    windows = label_move_windows(
        events=events, event=event, now=now, window_hours=window_hours
    )
    limit = MAX_PROJECTS * CONSEQUENCE_PROJECT_BATCHES
    projects = projects_in_scope(workspace=workspace, scope=scope)
    if after_project is not None:
        projects = projects.filter(pk__gt=after_project)
    project_ids = [str(pk) for pk in projects.values_list("pk", flat=True)[: limit + 1]]
    covered = project_ids[:limit]
    finished = len(project_ids) <= limit
    truncated = False
    combined = merge_verdict_counts(counts, {})
    for offset in range(0, len(covered), MAX_PROJECTS):
        if deadline is not None and monotonic() >= deadline:
            finished = False
            break
        batch = covered[offset : offset + MAX_PROJECTS]
        base = {
            "resource_id": str(resource.pk),
            "kind": resource.kind,
            "project_ids": batch,
        }
        session = RuntimeReadSession(
            V2AnalyticsQueryService(), deadline=ReadDeadline.start(3000)
        )
        before = RuntimeFacts(
            scope=scope,
            resource=resource,
            workspace=workspace,
            query=base,
            session=session,
        ).read(start=windows["before"]["from"], end=windows["before"]["to"])
        after = RuntimeFacts(
            scope=scope,
            resource=resource,
            workspace=workspace,
            query=base,
            session=session,
        ).read(start=windows["after"]["from"], end=windows["after"]["to"])
        cohorts = move_cohorts(
            before, after, event=event, resource=resource, complete=windows["complete"]
        )
        truncated = truncated or before.truncated or after.truncated
        part = verdict_counts(
            regression_verdict(
                cohorts.old_metrics,
                cohorts.new_metrics,
                complete=windows["complete"],
            )["by_agent"]
        )
        part.update(
            before_traces=cohorts.pooled_before["traces"],
            after_traces=cohorts.pooled_after["traces"],
            agents=len(cohorts.common),
        )
        combined = merge_verdict_counts(combined, part)
        after_project = batch[-1]
    verdict = counts_verdict(combined, complete=windows["complete"])
    return {
        "verdict": verdict["verdict"],
        "trigger": verdict["trigger"],
        "complete": windows["complete"],
        "ends_at": windows["ends_at"],
        "before_traces": combined["before_traces"],
        "after_traces": combined["after_traces"],
        "agents": combined["agents"],
        # Some project is unread: after the cursor, or inside a batch.
        "truncated": truncated or not finished,
        "finished": finished,
        "after_project": after_project,
        "counts": combined,
    }


# The most co-loaded skills one card lists; changed rows come first.
ATTRIBUTION_CO_LOADED_LIMIT = 20
# Fixed, public reasons for a soft-failed attribution; never a raw message.
ATTRIBUTION_REASONS = {
    "runtime_read_budget_exceeded": "deadline",
    "runtime_read_too_large": "overflow",
    "runtime_read_unavailable": "unavailable",
}


def multi_skill_attribution(
    *,
    before: RuntimeFacts,
    after: RuntimeFacts,
    cohorts: MoveCohorts,
    event: HubSkillLabelEvent | None,
    window: str,
) -> dict[str, Any]:
    """Context for the move card: which other skills loaded in the same traces.

    Association only. It reads the cohorts move_cohorts already judged and never
    changes them or the verdict. A failed read (deadline, overflow, store
    unavailable) answers {available: False, reason} and nothing else changes.
    """
    try:
        return _multi_skill_attribution(
            before=before, after=after, cohorts=cohorts, event=event, window=window
        )
    except SkillsHubError as exc:
        reason = ATTRIBUTION_REASONS.get(exc.code)
        if reason is None:
            raise
        return {"available": False, "reason": reason}


def _multi_skill_attribution(
    *,
    before: RuntimeFacts,
    after: RuntimeFacts,
    cohorts: MoveCohorts,
    event: HubSkillLabelEvent | None,
    window: str,
) -> dict[str, Any]:
    # The same-agent cohort drives the verdict; attribute exactly that one.
    sides = {
        "before": (
            before,
            [row for row in cohorts.old_loads if agent_key(row) in cohorts.common],
        ),
        "after": (
            after,
            [row for row in cohorts.new_loads if agent_key(row) in cohorts.common],
        ),
    }
    members = sorted({trace_key(row) for _, loads in sides.values() for row in loads})
    rows: list[dict[str, Any]] = []
    if any(
        not isinstance(trace_id, str)
        or not trace_id
        or len(trace_id) > MEMBER_TRACE_ID_MAX_LENGTH
        for _, trace_id in members
    ):
        # Dropping such a trace would make it read as single-skill; reject.
        raise SkillsHubError(
            "runtime_read_too_large",
            "The traces in this comparison cannot be attributed.",
            status=503,
        )
    if members:
        # The builder's project check is against the comparison's authorized
        # projects, not against the members it is about to read.
        builder = SkillRuntimeQueryBuilder(
            project_ids=sorted(set(before.projects) | set(after.projects)),
            start=min(before.start, after.start),
            end=max(before.end, after.end),
        )
        rows = read_runtime_statement(
            before.session,
            builder.build_member_loads(members=members),
            max_rows=MEMBER_LOAD_LIMIT,
        )
    member_set = set(members)
    by_trace: defaultdict[tuple[str, str], set[tuple[str, str, str]]] = defaultdict(set)
    for row in rows:
        if trace_key(row) in member_set:
            by_trace[trace_key(row)].add(
                (
                    str(row["skill_id"]),
                    str(row["skill_version_id"]),
                    str(row["skill_digest"]),
                )
            )
    # Rows of the moved skill itself are judged against its own versions first,
    # so an archived moved skill cannot make every trace look multi-skill.
    own = {(str(v.skill_id), str(v.pk), v.digest) for v in before.versions.values()}
    others: set[tuple[str, str, str]] = set()
    for identities in by_trace.values():
        others |= identities - own
    # Names come only from live skills in the request's own workspace scope,
    # looked up for these version ids. Nothing read from ClickHouse is echoed.
    catalogue = (
        {
            str(version.pk): version
            for version in HubSkillVersion.objects.filter(
                skill__in=resources_for_scope(scope=before.scope, kind="skill"),
                pk__in=sorted(uuid_values(version for _, version, _ in others)),
            ).select_related("skill")
        }
        if others
        else {}
    )

    def resolve(identity: tuple[str, str, str]) -> HubSkillVersion | None:
        skill_id, version_id, digest = identity
        known = catalogue.get(version_id)
        if known is None or str(known.skill_id) != skill_id or known.digest != digest:
            return None
        return known

    summary: dict[str, dict[str, Any]] = {}
    unrecognized: dict[str, int] = {}
    co_loaded_by_side: dict[str, dict[str, dict[str, Any]]] = {}
    multi_traces: dict[str, set[tuple[str, str]]] = {}
    for side, (_, loads) in sides.items():
        traces = {trace_key(row) for row in loads}
        multi: set[tuple[str, str]] = set()
        unknown_traces: set[tuple[str, str]] = set()
        co_loaded: dict[str, dict[str, Any]] = {}
        for trace in sorted(traces):
            for identity in sorted(by_trace.get(trace, set()) - own):
                # Any other identity, named or not, ends "only this skill".
                multi.add(trace)
                known = resolve(identity)
                if known is None:
                    unknown_traces.add(trace)
                    continue
                entry = co_loaded.setdefault(
                    str(known.skill_id),
                    {"name": known.skill.name, "versions": set(), "traces": set()},
                )
                entry["versions"].add(known.number)
                entry["traces"].add(trace)
        summary[side] = {"traces": len(traces), "multi_skill_traces": len(multi)}
        unrecognized[side] = len(unknown_traces)
        co_loaded_by_side[side] = co_loaded
        multi_traces[side] = multi

    co_rows: list[dict[str, Any]] = []
    for skill_id in set(co_loaded_by_side["before"]) | set(co_loaded_by_side["after"]):
        old = co_loaded_by_side["before"].get(skill_id)
        new = co_loaded_by_side["after"].get(skill_id)
        present = new if new is not None else old
        if present is None:
            continue
        old_versions = sorted(old["versions"]) if old else []
        new_versions = sorted(new["versions"]) if new else []
        co_rows.append(
            {
                "skill_id": skill_id,
                "name": present["name"],
                "before_versions": old_versions,
                "after_versions": new_versions,
                "before_traces": len(old["traces"]) if old else 0,
                "after_traces": len(new["traces"]) if new else 0,
                "changed": set(old_versions) != set(new_versions),
            }
        )
    co_rows.sort(
        key=lambda row: (
            not row["changed"],
            -(row["before_traces"] + row["after_traces"]),
            row["name"],
            row["skill_id"],
        )
    )
    alone = {
        side: [row for row in loads if trace_key(row) not in multi_traces[side]]
        for side, (_, loads) in sides.items()
    }
    event_id = str(event.pk) if event else None
    links = {
        "before": before.metric_links(
            alone["before"],
            event_id=event_id,
            side="before",
            version_id=cohorts.old_id,
        ),
        "after": after.metric_links(
            alone["after"],
            event_id=event_id,
            side="after",
            version_id=cohorts.new_id,
        ),
    }
    comparison_snapshots(links, event=event, window=window)
    return {
        "available": True,
        "before": summary["before"],
        "after": summary["after"],
        "co_loaded": co_rows[:ATTRIBUTION_CO_LOADED_LIMIT],
        "unrecognized": unrecognized,
        "only_this_skill": {
            "agents": len(
                {agent_key(row) for row in alone["before"]}
                & {agent_key(row) for row in alone["after"]}
            ),
            "metrics": compare_metrics(
                before.metrics(alone["before"]), after.metrics(alone["after"])
            ),
            "links": links,
        },
    }


def comparison(*, principal, workspace, query):
    # A cursor page reuses the move and clock page 1 resolved. A newer move or a
    # later "now" would change the rows the cursor's page key walks. Each page
    # re-signs the same pin, so a long walk keeps page 1's clock past max_age.
    # Spans ingested late with timestamps before the pinned clock can still
    # change rows.
    pin = cursor_pin(
        query=query,
        identity=query_identity(
            principal=principal, query=query, projection="comparison"
        ),
    )
    resource = get_resource(
        principal=principal, resource_id=query["resource_id"], kind=query["kind"]
    )
    event = next_pin = None
    if "before_from" in query:
        windows = {
            "before": {"from": query["before_from"], "to": query["before_to"]},
            "after": {"from": query["after_from"], "to": query["after_to"]},
            "complete": True,
            "ends_at": query["after_to"],
            "before_cut_at": None,
            "hours_elapsed": 0,
            "hours_total": 0,
        }
    else:
        now = pin["now"] if pin else (query.get("as_of") or timezone.now())
        event_id = pin["event_id"] if pin else query.get("event_id")
        events = resource.label_events.filter(label=query["label"], created_at__lte=now)
        event = (
            events.filter(pk=event_id).first()
            if event_id
            else events.order_by("-created_at", "-id").first()
        )
        if event is None and event_id:
            raise SkillsHubError(
                "runtime_event_not_found",
                "This label move cannot be opened.",
                status=404,
            )
        if event is not None:
            next_pin = {"event_id": str(event.pk), "now": now.isoformat()}
        hours = int(query["window"][:-1]) * (24 if query["window"][-1] == "d" else 1)
        windows = label_move_windows(
            events=events, event=event, now=now, window_hours=hours
        )
    base = {
        key: value
        for key, value in query.items()
        if key in {"resource_id", "kind", "project_ids"}
    }
    if resource.kind == "agent_context":
        base["_context_comparison"] = True
    session = RuntimeReadSession(
        V2AnalyticsQueryService(), deadline=ReadDeadline.start(3000)
    )
    before = RuntimeFacts(
        principal=principal, workspace=workspace, query=base, session=session
    ).read(**{"start": windows["before"]["from"], "end": windows["before"]["to"]})
    after = RuntimeFacts(
        principal=principal, workspace=workspace, query=base, session=session
    ).read(**{"start": windows["after"]["from"], "end": windows["after"]["to"]})
    if event is None and "before_from" not in query:
        before.loads, after.loads = [], []
        windows.update(complete=True, ends_at=None)
    cohorts = move_cohorts(
        before, after, event=event, resource=resource, complete=windows["complete"]
    )
    old_id, new_id, version_field = (
        cohorts.old_id,
        cohorts.new_id,
        cohorts.version_field,
    )
    old_loads, new_loads = cohorts.old_loads, cohorts.new_loads
    before_agents, after_agents, moved_agents = (
        cohorts.before_agents,
        cohorts.after_agents,
        cohorts.moved_agents,
    )
    common = cohorts.common
    old_metrics, new_metrics = cohorts.old_metrics, cohorts.new_metrics
    verdict = cohorts.verdict
    pooled_before, pooled_after = cohorts.pooled_before, cohorts.pooled_after
    rows = [
        {
            "agent": before.agent(key),
            "metrics": compare_metrics(
                old_metrics.get(key, before.metrics([])),
                new_metrics.get(key, after.metrics([])),
            ),
            "page_key": json.dumps(key, separators=(",", ":")),
        }
        for key in sorted(before_agents.keys() | after_agents.keys())
    ]
    rows, cursor = page_rows(
        rows, principal=principal, query=query, projection="comparison", pin=next_pin
    )
    visible = {tuple(row["agent"]["key"]) for row in rows}
    dependencies = list(
        scoped_dependencies(
            principal, HubSkillVersion.objects.filter(skill_id__in=before.contexts)
        )
    )
    rules = {
        str(row.parent_version_id): "pinned"
        if "version" in row.requested_selector
        else "following"
        for row in dependencies
        if row.child_skill_id == resource.pk
    }
    adoption = (
        [
            {
                "agent": after.agent(key),
                **adoption_state(
                    [
                        {**row, "skill_version_id": row[version_field]}
                        for row in after_agents.get(key, [])
                    ],
                    to_version_id=new_id,
                    context_rules=rules,
                ),
            }
            for key in sorted(visible)
        ]
        if event
        else []
    )
    for row in adoption:
        old = [
            load
            for load in after_agents.get(tuple(row["agent"]["key"]), [])
            if str(load[version_field]) != new_id
        ]
        row.update(after.navigation(old))
    changed = []
    if event and resource.kind == "agent_context":

        def closure(identity):
            return {
                str(row.child_skill_id): {
                    "name": row.child_skill.name,
                    "version_id": str(row.child_version_id),
                    "version": row.child_version.number,
                }
                for row in dependencies
                if str(row.parent_version_id) == identity
            }

        changed = closure_diff(closure(old_id), closure(new_id))
    control_loads = (
        [row for row in after.loads if str(row[version_field]) == old_id]
        if event
        else []
    )
    control = (
        {
            "version": event.from_version,
            "agents": len({agent_key(row) for row in control_loads}),
            "metrics": compare_metrics(
                before.metrics([]), after.metrics(control_loads)
            ),
        }
        if event and control_loads
        else None
    )
    all_before, all_after = before.metrics(old_loads), after.metrics(new_loads)
    event_id = str(event.pk) if event else None
    old_version = old_id if resource.kind == "skill" else None
    new_version = new_id if resource.kind == "skill" else None
    all_links = {
        "before": before.metric_links(
            old_loads, event_id=event_id, side="before", version_id=old_version
        ),
        "after": after.metric_links(
            new_loads, event_id=event_id, side="after", version_id=new_version
        ),
    }
    same_links = {
        "before": before.metric_links(
            [row for row in old_loads if agent_key(row) in common],
            event_id=event_id,
            side="before",
            version_id=old_version,
        ),
        "after": after.metric_links(
            [row for row in new_loads if agent_key(row) in common],
            event_id=event_id,
            side="after",
            version_id=new_version,
        ),
    }
    for row in rows:
        key = tuple(row["agent"]["key"])
        row["links"] = {
            "before": before.metric_links(
                before_agents.get(key, []),
                event_id=event_id,
                side="before",
                version_id=old_version,
                agent=key,
            ),
            "after": after.metric_links(
                moved_agents.get(key, []),
                event_id=event_id,
                side="after",
                version_id=new_version,
                agent=key,
            ),
        }
    if control:
        control["links"] = {
            "after": after.metric_links(
                control_loads, event_id=event_id, side="after", version_id=old_version
            )
        }
    for links in [all_links, same_links, *(row["links"] for row in rows)]:
        comparison_snapshots(links, event=event, window=query["window"])
    result = {
        "event_id": str(event.pk) if event else None,
        "label": query["label"],
        "from_version": event.from_version if event else None,
        "to_version": event.to_version if event else None,
        "from_version_id": old_id,
        "to_version_id": new_id,
        "moved_at": event.created_at if event else None,
        "window": query["window"],
        "before_cut_at": windows["before_cut_at"],
        "ends_at": windows["ends_at"],
        "complete": windows["complete"],
        **{key: value for key, value in verdict.items() if key != "by_agent"},
        "collecting": {
            "hours_elapsed": windows["hours_elapsed"],
            "hours_total": windows["hours_total"],
            "traces_so_far": all_after["traces"],
        }
        if not windows["complete"] and not verdict["so_far"]
        else None,
        "same_agents": {
            "agents": len(common),
            "metrics": compare_metrics(pooled_before, pooled_after),
            "links": same_links,
        },
        "all_agents": {
            "metrics": compare_metrics(all_before, all_after),
            "links": all_links,
        },
        "control": control,
        "by_agent": [row for row in rows if tuple(row["agent"]["key"]) in common],
        "adoption": adoption,
        "changed_skills": changed,
        "links": all_links,
        "next_cursor": cursor,
        "truncated": before.truncated or after.truncated,
        "totals_note": TOTALS_NOTE,
        "consequence": consequence_payload(event),
    }
    # Last, after every other field: the member read spends the request's one
    # deadline, and a failed read must leave the rest of the card as it was.
    result["attribution"] = (
        multi_skill_attribution(
            before=before,
            after=after,
            cohorts=cohorts,
            event=event,
            window=query["window"],
        )
        if resource.kind == "skill"
        else None
    )
    return result
