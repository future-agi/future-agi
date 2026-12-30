import ast
import io
import statistics
from collections.abc import Iterable, Mapping
from itertools import islice
from typing import Any, cast

import pandas as pd
import structlog
from django.db import transaction
from django.db.models import (
    Avg,
    Case,
    Count,
    Exists,
    F,
    FloatField,
    IntegerField,
    JSONField,
    OuterRef,
    Q,
    Subquery,
    Value,
    When,
)
from django.db.models.constants import LOOKUP_SEP
from django.db.models.fields import CharField
from django.db.models.fields.json import KeyTextTransform
from django.db.models.functions import Cast, Coalesce, Concat, JSONObject, Round
from django.http import FileResponse
from django.utils import timezone
from rest_framework.decorators import action
from rest_framework.permissions import IsAuthenticated
from rest_framework.request import Request
from rest_framework.viewsets import ModelViewSet

from common.utils.page_limits import clamp_page_size, enforce_page_size
from model_hub.models.choices import AnnotationTypeChoices
from model_hub.models.develop_annotations import AnnotationsLabels
from model_hub.models.score import Score
from model_hub.serializers.develop_annotations import (
    AnnotationProjectVersionMapperSerializer,
)
from tfc.routers import primary_required, uses_db
from tfc.utils.base_viewset import (
    BaseModelViewSetMixin,
    no_rows_q,
    withholds_workspace_rows,
)
from tfc.utils.error_codes import get_error_message, get_specific_error_message
from tfc.utils.general_methods import GeneralMethods
from tfc.utils.pagination import MAX_PAGE_SIZE
from tfc.utils.parse_errors import parse_serialized_errors
from tracer.db_routing import DATABASE_FOR_PROJECT_VERSION_IDS
from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.observation_span import EvalLogger, ObservationSpan
from tracer.models.project import Project
from tracer.models.project_version import ProjectVersion, ProjectVersionWinner
from tracer.models.trace import Trace
from tracer.serializers.project import ProjectVersionExportSerializer
from tracer.serializers.project_version import (
    ProjectVersionRunsQuerySerializer,
    ProjectVersionSerializer,
)
from tracer.services.analysis_retention import (
    fence_analysis_sources,
    read_session_aliases,
    retire_instant_tasks_for_spans,
)
from tracer.services.clickhouse.v2 import get_reader, span_writer
from tracer.services.eval_tasks.entries import soft_delete_eval_results
from tracer.utils.bounded_csv import escape_csv_formula
from tracer.utils.filters import ColType, FilterEngine
from tracer.utils.helper import (
    get_default_project_version_config,
    get_default_trace_config,
    update_column_config_based_on_eval_config,
    update_run_column_config_based_on_annotations,
)
from tracer.utils.sql_queries import SQL_query_handler

logger = structlog.get_logger(__name__)
_VERSION_SPAN_BATCH_SIZE = 1000
# Trace ids bound into one statement of the run insights read. Parameters are
# inlined (about 40 bytes a UUID) and ClickHouse parses at most max_query_size
# (256 KiB) of a statement.
_INSIGHTS_TRACE_BATCH_SIZE = 2500

## TODO: need a major revamp. queries are wrong.


def _widen_range(
    ranges: dict[str, tuple[float, float]], trace_id: str, value: float
) -> None:
    low, high = ranges.get(trace_id, (value, value))
    ranges[trace_id] = (min(low, value), max(high, value))


def _outlier_trace_ids(
    ranges: dict[str, tuple[float, float]], mean: float, std: float
) -> set[str]:
    """The traces with a value more than 1.96 standard deviations from the mean.
    The one furthest from the mean is the lowest or the highest of a trace."""
    if not std:
        return set()
    return {
        trace_id
        for trace_id, (low, high) in ranges.items()
        if max(abs((low - mean) / std), abs((high - mean) / std)) > 1.96
    }


def _parse_zero_based_pagination(
    raw_page_number: int | str | None,
    raw_page_size: int | str | None,
    *,
    default_page_size: int = 30,
    max_page_size: int | None = None,
) -> tuple[int, int]:
    """Parse zero-based ``page_number`` and clamp ``page_size`` to API bounds."""
    try:
        page_number = max(0, int(raw_page_number)) if raw_page_number is not None else 0
    except (TypeError, ValueError):
        page_number = 0
    page_size = clamp_page_size(
        raw_page_size, default=default_page_size, max_page_size=max_page_size
    )
    return page_number, page_size


def _referenced_fields(conditions: Q) -> set[str]:
    """Names of the fields and annotations that ``conditions`` look up."""
    names: set[str] = set()
    for child in conditions.children:
        if isinstance(child, Q):
            names |= _referenced_fields(child)
        elif isinstance(child, tuple):
            names.add(child[0].split(LOOKUP_SEP)[0])
    return names


def _run_ids_q(run_ids: list) -> Q:
    """Match spans of ``run_ids``, where None stands for spans without a run."""
    condition = Q(project_version_id__in=[i for i in run_ids if i is not None])
    if None in run_ids:
        condition |= Q(project_version_id__isnull=True)
    return condition


def _sort_rollup_name(column_id: str, col_type: str) -> str | None:
    """Name of the rollup a score sort reads, or None for any other column.

    A column is ``<id>``, or ``<id>**<choice>`` for the share of one choice.
    """
    score_id, *choices = column_id.split("**")
    if len(choices) > 1 or choices == [""]:
        return None
    if col_type == ColType.EVAL_METRIC.value:
        return f"metric_{score_id}"
    if col_type == ColType.ANNOTATION_RUNS.value:
        return f"annotation_{score_id}"
    if col_type == ColType.ANNOTATION.value and not choices:
        return f"annotation_{score_id}"
    return None


def _run_rank(winner_config: dict[str, Any], run_id: Any) -> int:
    """Rank of a run in the winner config, or 0 for a run without one."""
    rank: int = winner_config.get(str(run_id), {}).get("rank", 0)
    return rank


def _filter_and_sort_by_rank(
    rows: Iterable[Mapping[str, Any]],
    winner_config: dict[str, Any],
    rank_filters: list[dict[str, Any]],
    directions: list[str],
) -> list[dict[str, Any]]:
    """Filter and sort runs by rank. Runs of equal rank keep their given order."""
    ranked: list[dict[str, Any]] = [
        {**row, "rank": _run_rank(winner_config, row["project_version_id"])}
        for row in rows
    ]
    # NORMAL reads the rank from the row itself, whichever family was sent.
    ranked = FilterEngine(ranked).apply_filters(
        [
            {
                "column_id": "rank",
                "filter_config": {
                    **rank_filter["filter_config"],
                    "col_type": ColType.NORMAL.value,
                },
            }
            for rank_filter in rank_filters
        ]
    )
    for direction in directions:
        ranked = sorted(
            ranked, key=lambda row: row["rank"], reverse=direction == "desc"
        )
    return ranked


def _get_request_organization(request):
    if hasattr(request, "organization"):
        return request.organization
    user = getattr(request, "user", None)
    if user is None or not getattr(user, "is_authenticated", False):
        return None
    from accounts.utils import get_user_organization

    return get_user_organization(user)


def _project_workspace_scope_q(request, project_prefix="project__"):
    workspace = getattr(request, "workspace", None)
    if not workspace:
        # A request that reads no workspace rows reads no project; otherwise
        # the caller's organization filter is the whole scope.
        if withholds_workspace_rows(request):
            return no_rows_q()
        return Q()

    workspace_field = f"{project_prefix}workspace"
    organization_field = f"{project_prefix}organization_id"
    organization = _get_request_organization(request)
    organization_id = getattr(workspace, "organization_id", None) or getattr(
        organization, "id", None
    )

    if getattr(workspace, "is_default", False):
        return (
            Q(**{workspace_field: workspace})
            | Q(
                **{
                    f"{workspace_field}__is_default": True,
                    f"{workspace_field}__organization_id": organization_id,
                }
            )
            | Q(
                **{
                    f"{workspace_field}__isnull": True,
                    organization_field: organization_id,
                }
            )
        )
    return Q(**{workspace_field: workspace})


def _retire_version_only_span_evaluations(
    project_version, retired_trace_ids, fenced_project_ids
):
    """Retire Instant span copies and configured eval results of version spans.

    A span's version FK is independent of its trace's, so the trace tree does
    not reach spans whose trace is outside the deleted versions' trace set.
    The caller holds the project fence inside a transaction on "default".
    ``fenced_project_ids`` names projects whose analysis epoch this delete has
    already advanced; a project is added once its version-only spans fence it.
    """
    project_id = project_version.project_id
    spans = ObservationSpan.no_workspace_objects.using("default").filter(
        project_version_id=project_version.id, project_id=project_id
    )
    if retired_trace_ids:
        # The trace tree already retired the derived state of these spans.
        spans = spans.exclude(trace_id__in=retired_trace_ids)
    selected = (
        spans.select_for_update(no_key=True)
        .order_by("pk")
        .values_list("pk", "trace_id")
        .iterator(chunk_size=_VERSION_SPAN_BATCH_SIZE)
    )
    while sources := list(islice(selected, _VERSION_SPAN_BATCH_SIZE)):
        if project_id not in fenced_project_ids:
            # Without a trace of this project in the delete, the trace tree did
            # not advance its analysis epoch or retire its in-flight Instant
            # runs. Do both once, before the first copy and eval sweep.
            fence_analysis_sources(project_version.project)
            fenced_project_ids.add(project_id)
        # Instant tasks are tombstoned under their lock before the eval sweep,
        # matching the trace tree's ordering.
        retire_instant_tasks_for_spans(project_version.project, sources)
        # Only a configured result has a project owner to check.
        soft_delete_eval_results(
            EvalLogger.no_workspace_objects.filter(
                custom_eval_config__project_id=project_id,
                observation_span_id__in=[span_id for span_id, _ in sources],
                trace_id=F("observation_span__trace_id"),
            )
        )


@primary_required
def _soft_delete_project_version_tree(project_versions):
    from tracer.services.derived_metrics.pg_response_hooks import (
        cooperative_pg_response_writer,
    )
    from tracer.views.trace import _soft_delete_trace_tree

    project_versions = list(project_versions)
    if not project_versions:
        return []
    # A ClickHouse read, so before the projects are locked. A trace added to
    # another session meanwhile leaves that session to the queued retry.
    session_ids = list(
        Trace.no_workspace_objects.using("default")
        .filter(
            project_version_id__in=[version.id for version in project_versions],
            session_id__isnull=False,
        )
        .order_by()
        .values_list("session_id", flat=True)
        .distinct()
    )
    session_aliases = read_session_aliases(session_ids)

    with cooperative_pg_response_writer(), transaction.atomic(using="default"):
        # Bulk requests must acquire every project fence before any child lock.
        list(
            Project._base_manager.using("default")
            .select_for_update(no_key=True)
            .filter(pk__in={version.project_id for version in project_versions})
            .order_by("pk")
            .values_list("pk", flat=True)
        )
        traces = list(
            Trace.no_workspace_objects.using("default")
            .filter(project_version_id__in=[version.id for version in project_versions])
            .only("id", "project_id", "session_id")
            .order_by()
        )
        # Reuse retirement-before-eval-sweep ordering and the same transaction;
        # capture trace/session lineage before the source rows are tombstoned.
        _soft_delete_trace_tree(traces, session_aliases=session_aliases)
        retired_trace_ids = [trace.id for trace in traces]
        # The trace tree advanced the analysis epoch of each of these projects.
        fenced_project_ids = {trace.project_id for trace in traces}

        now = timezone.now()
        deleted_ids = []
        for project_version in project_versions:
            project_version.winner_version.update(deleted=True, deleted_at=now)
            # Spans outside the trace set keep derived evaluation state until
            # it is retired here, before their tombstone below.
            _retire_version_only_span_evaluations(
                project_version, retired_trace_ids, fenced_project_ids
            )
            # Span and trace version FKs are independently nullable. Preserve
            # the direct version cascade even for spans outside its trace set.
            # Spans of another project keep their own lifecycle.
            version_spans = project_version.observation_spans.filter(
                project_id=project_version.project_id
            )
            # Their traces stay live, so no trace tombstone covers them: the
            # deleted rows go to ClickHouse ``spans`` after commit.
            span_ids = (
                list(version_spans.values_list("pk", flat=True))
                if span_writer.span_dual_write_enabled()
                else []
            )
            version_spans.update(deleted=True, deleted_at=now, updated_at=now)
            span_writer.mirror_stored_spans_on_commit(span_ids)

            project_version.deleted = True
            project_version.deleted_at = now
            project_version.save(update_fields=["deleted", "deleted_at", "updated_at"])
            deleted_ids.append(str(project_version.id))

    return deleted_ids


class ProjectVersionView(BaseModelViewSetMixin, ModelViewSet):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]
    serializer_class = ProjectVersionSerializer

    _MUTATING_ACTIONS = frozenset(
        {
            "create",
            "update",
            "partial_update",
            "destroy",
            "delete_runs",
            "project_version_winner",
            "update_project_version_config",
            "add_annotations",
        }
    )

    def check_permissions(self, request: Request) -> None:
        super().check_permissions(request)
        if self.action not in self._MUTATING_ACTIONS:
            return
        org = _get_request_organization(request)
        if org is None:
            self.permission_denied(
                request, message="An active organization is required."
            )
        if getattr(request, "workspace", None) is not None:
            return
        has_global_access = getattr(request.user, "has_global_workspace_access", None)
        if has_global_access is None or not has_global_access(org):
            self.permission_denied(request, message="Select a workspace first.")

    def get_queryset(self):
        if (
            getattr(self.request, "workspace", None) is None
            and getattr(self.request, "organization", None) is None
        ):
            return ProjectVersion.objects.none()

        project_version_id = self.kwargs.get("pk")

        request_organization = _get_request_organization(self.request)
        if request_organization is None:
            return ProjectVersion.objects.none()

        # Get base queryset with automatic filtering from mixin, then add an
        # explicit organization and live-parent guard for ProjectVersion's project FK.
        query_Set = (
            super()
            .get_queryset()
            .filter(project__organization=request_organization, project__deleted=False)
        )

        if project_version_id:
            return query_Set.filter(id=project_version_id)

        project_id = self.request.query_params.get("project_id")
        search_name = self.request.query_params.get("search_name", "")
        deleted_param = self.request.query_params.get("deleted", "false")
        is_deleted = str(deleted_param).strip().lower() == "true"

        if search_name:
            query_Set = query_Set.filter(name__icontains=search_name)

        if project_id:
            query_Set = query_Set.filter(project_id=project_id)

        query_Set = query_Set.filter(deleted=is_deleted)

        return query_Set

    def perform_destroy(self, instance):
        _soft_delete_project_version_tree([instance])

    def create(self, request, *args, **kwargs):
        """
        Create a new project version.
        """
        try:
            serializer = self.get_serializer(data=request.data)

            if serializer.is_valid():
                project = serializer.validated_data.get("project")

                # Get the count of existing versions for this project.
                version_manager = getattr(
                    ProjectVersion, "no_workspace_objects", ProjectVersion.objects
                )
                version_num = (
                    version_manager.filter(project=project, deleted=False).count() + 1
                )
                version = f"v{version_num}"

                serializer.validated_data["version"] = version
                serializer.validated_data["config"] = get_default_trace_config()
                project_version = serializer.save()

                return self._gm.success_response(
                    {
                        "project_version_id": str(project_version.id),
                        "version": project_version.version,
                    }
                )
            return self._gm.bad_request(parse_serialized_errors(serializer))
        except Exception as e:
            logger.exception(f"Error in creating project version: {str(e)}")
            return self._gm.bad_request(
                get_error_message("ERROR_CREATING_PROJECT_VERSION")
            )

    @action(detail=False, methods=["post"])
    def project_version_winner(self, request, *args, **kwargs):
        try:
            project_id = self.request.data.get("project_id")
            req_config = self.request.data.get("config")
            parsed_config = req_config
            if parsed_config is None:
                return self._gm.bad_request(get_error_message("CONFIG_MISSING"))

            request_organization = _get_request_organization(self.request)
            if request_organization is None:
                return self._gm.bad_request(get_error_message("PROJECT_NOT_FOUND"))
            project = Project.objects.get(
                _project_workspace_scope_q(self.request, project_prefix=""),
                id=project_id,
                organization=request_organization,
                deleted=False,
            )
            result = {}

            # CH25-TODO(wave-3): ``per_project_version_metric_aggregate``
            # now exists on CHSpanReader (wave-3 commit 93c5c415f) and
            # returns dict[pv_id, {avg_latency_root, avg_cost, ...}]. The
            # CH span aggregate IS now unblocked. What still gates the
            # migration is the inner EvalLogger Subquery+OuterRef chain
            # (``metric_<config.id>`` annotations) which is fused into the
            # outer queryset's annotate() — replacing it requires:
            #   (1) CH per-pv aggregate via per_project_version_metric_aggregate(pv_ids)
            #   (2) PG batched EvalLogger aggregate keyed on
            #       (project_version_id, custom_eval_config_id), reproducing the
            #       float/bool/str_list discrimination in Python
            #   (3) reassembling each ``obj`` to the exact JSON shape the
            #       consumer loop at lines ~369-395 reads: dict with
            #       ``avg_latency_ms``, ``avg_cost``, and ``metric_<config.id>``
            #       keys where the metric value is ``{"score": <float>}`` for
            #       numeric/bool and ``{"<choice>": {"score": <float>}}`` for
            #       str_list. Producing the WRONG shape silently mis-computes
            #       project_version winner scores — a P1 regression risk.
            # Deferred: shape-preservation refactor is out of scope for the
            # bulk migration chunk. Tracked as a follow-up.
            # The winner is persisted: include newly written spans and eval results.
            # EvalLogger subqueries inherit this outer query's primary alias.
            # Build the base query with all necessary annotations
            base_query = (
                ObservationSpan.objects.using("default")
                .filter(project=project)
                .exclude(project_version_id__isnull=True)
                .values("project_version_id")
                .annotate(
                    avg_latency_ms=Coalesce(
                        Round(
                            Avg(
                                Case(
                                    When(parent_span_id__isnull=True, then="latency_ms")
                                )
                            ),
                            2,
                        ),
                        0.0,
                    ),
                    avg_cost=Coalesce(
                        Round(Avg("cost", output_field=FloatField()), 8),
                        0.0,
                    ),
                )
            )

            # Create a subquery for each eval config ID from project config
            project_config = project.config or get_default_project_version_config()
            # Add annotations for each eval metric dynamically

            # This independent query also needs primary, including its ID subquery.
            # Get all eval configs from the project version
            eval_configs = (
                CustomEvalConfig.objects.using("default")
                .filter(
                    id__in=EvalLogger.objects.filter(observation_span__project=project)
                    .values("custom_eval_config_id")
                    .distinct(),
                    deleted=False,
                )
                .select_related("eval_template")
            )

            # Add annotations for each eval metric dynamically
            for config in eval_configs:
                choices = (
                    config.eval_template.choices
                    if config.eval_template.choices
                    else None
                )

                metric_subquery = (
                    EvalLogger.objects.filter(
                        trace__project_version_id=OuterRef("project_version_id"),
                        custom_eval_config_id=config.id,
                    )
                    .exclude(Q(output_str="ERROR") | Q(error=True))
                    .values("custom_eval_config_id")
                    .annotate(
                        float_score=Round(Avg("output_float") * 100, 2),
                        bool_score=Round(
                            Avg(
                                Case(
                                    When(output_bool=True, then=100.0),
                                    When(output_bool=False, then=0.0),
                                    default=None,
                                    output_field=FloatField(),
                                )
                            ),
                            2,
                        ),
                        str_list_score=JSONObject(
                            **{
                                f"{value}": JSONObject(
                                    score=Round(
                                        100.0
                                        * Count(
                                            Case(
                                                When(
                                                    output_str_list__contains=[value],
                                                    then=1,
                                                ),
                                                default=None,
                                                output_field=IntegerField(),
                                            )
                                        )
                                        / Count("output_str_list"),
                                        2,
                                    )
                                )
                                for value in choices or []
                            }
                        ),
                    )
                    .values("float_score", "bool_score", "str_list_score")[:1]
                )

                base_query = base_query.annotate(
                    **{
                        f"metric_{config.id}": Case(
                            When(
                                Exists(
                                    EvalLogger.objects.filter(
                                        trace__project_version_id=OuterRef(
                                            "project_version_id"
                                        ),
                                        custom_eval_config_id=config.id,
                                        output_float__isnull=False,
                                    )
                                ),
                                then=JSONObject(
                                    score=Subquery(
                                        metric_subquery.values("float_score")
                                    )
                                ),
                            ),
                            When(
                                Exists(
                                    EvalLogger.objects.filter(
                                        trace__project_version_id=OuterRef(
                                            "project_version_id"
                                        ),
                                        custom_eval_config_id=config.id,
                                        output_bool__in=[True, False],
                                    )
                                ),
                                then=JSONObject(
                                    score=Subquery(metric_subquery.values("bool_score"))
                                ),
                            ),
                            When(
                                Exists(
                                    EvalLogger.objects.filter(
                                        trace__project_version_id=OuterRef(
                                            "project_version_id"
                                        ),
                                        custom_eval_config_id=config.id,
                                        output_str_list__isnull=False,
                                    )
                                ),
                                then=Subquery(metric_subquery.values("str_list_score")),
                            ),
                            default=None,
                            output_field=JSONField(),
                        )
                    }
                )

            rows = list(base_query)
            version_ids = [
                obj["project_version_id"]
                for obj in rows
                if obj.get("project_version_id") is not None
            ]
            versions_by_id = ProjectVersion.objects.filter(
                id__in=version_ids,
                project=project,
            ).in_bulk()
            versions_to_update = []

            for obj in rows:
                pv_id = obj["project_version_id"]
                project_version = versions_by_id.get(pv_id)
                if project_version is None:
                    continue
                total_score = 0
                for key, value in parsed_config.items():
                    if key == "avg_latency_ms":
                        total_score -= obj["avg_latency_ms"] * value
                    elif key == "avg_cost":
                        total_score += obj["avg_cost"] * value
                    else:
                        if "**" in key:
                            key_parts = key.split("**")
                            eval_id, choice = key_parts
                            req_obj = obj.get(f"metric_{eval_id}")

                            if (
                                req_obj is not None
                                and isinstance(req_obj, dict)
                                and choice in req_obj
                            ):
                                total_score += req_obj[choice]["score"] * value
                        else:
                            req_obj = obj.get(f"metric_{key}")
                            if (
                                req_obj is not None
                                and isinstance(req_obj, dict)
                                and "score" in req_obj
                            ):
                                total_score += req_obj["score"] * value

                project_version.avg_eval_score = total_score
                versions_to_update.append(project_version)
                result[project_version.id] = total_score

            if versions_to_update:
                ProjectVersion.objects.bulk_update(
                    versions_to_update, ["avg_eval_score"]
                )

            if not result:
                return self._gm.bad_request("No project versions found for project")

            # Create dict with project version scores and ranks
            version_scores = {
                str(version): {
                    "score": score,
                    "rank": None,  # Will be populated after sorting
                }
                for version, score in result.items()
            }

            # Sort versions by score and assign ranks
            sorted_versions = sorted(
                version_scores.items(), key=lambda x: x[1]["score"], reverse=True
            )
            current_rank = 1
            for i, (version_id, data) in enumerate(sorted_versions):
                if i > 0 and data["score"] == sorted_versions[i - 1][1]["score"]:
                    version_scores[version_id]["rank"] = version_scores[
                        sorted_versions[i - 1][0]
                    ]["rank"]
                else:
                    version_scores[version_id]["rank"] = current_rank
                    current_rank += 1

            winner_id = sorted_versions[0][0]
            winner = next(
                (pv for pv in versions_to_update if str(pv.id) == winner_id),
                None,
            )
            if winner is None:
                winner = ProjectVersion.objects.get(
                    id=winner_id,
                    project=project,
                )

            try:
                project_version_winner_qs = ProjectVersionWinner.objects.get(
                    project=project, eval_config=parsed_config
                )
                project_version_winner_qs.winner_version = winner
                project_version_winner_qs.version_mapper = version_scores
                project_version_winner_qs.save()
            except ProjectVersionWinner.DoesNotExist:
                ProjectVersionWinner.objects.create(
                    project=project,
                    eval_config=parsed_config,
                    winner_version=winner,
                    version_mapper=version_scores,
                )

            # updating rank
            # Update rank column config
            for col in project_config:
                if col.get("id") == "rank":
                    col["is_visible"] = True
                    break
            project.config = project_config
            project.save(update_fields=["config"])

            return self._gm.success_response(
                {"message": "Winner Eval Id is", "project_version_winner": winner.id}
            )

        except Exception as e:
            logger.exception(f"Error in updating project version winner: {str(e)}")

            return self._gm.bad_request(
                f"Error updating Project Version Winner: {get_error_message('ERROR_UPDATING_PROJECT_VERSION_WINNNER')}"
            )

    @action(detail=False, methods=["post"])
    def get_export_data(self, request, *args, **kwargs):
        # The CSV has no row count or next page to show that rows are missing, so
        # a page over the limit is refused, never shortened.
        enforce_page_size(request.query_params.get("page_size"))
        try:
            serializer = ProjectVersionExportSerializer(data=request.data)
            if serializer.is_valid():
                validated_data = serializer.validated_data
                project_id = validated_data["project_id"]
                project_version_ids = validated_data["runs_ids"]

            else:
                return self._gm.bad_request(serializer.errors)

            request_organization = _get_request_organization(request)
            if request_organization is None:
                return self._gm.bad_request(get_error_message("PROJECT_NOT_FOUND"))

            try:
                project = Project.objects.get(
                    _project_workspace_scope_q(request, project_prefix=""),
                    id=project_id,
                    organization=request_organization,
                    deleted=False,
                )
            except Project.DoesNotExist:
                return self._gm.bad_request(get_error_message("PROJECT_NOT_FOUND"))

            # CH25-TODO(wave-3): ``per_project_version_metric_aggregate``
            # (wave-3 commit 93c5c415f) covers the CH span aggregate part
            # of this export. Migration is still deferred for the same
            # reason as the winner rollup above (see CH25-TODO at ~208):
            # the EvalLogger Subquery+OuterRef metric_<config.id> shape
            # has to be reproduced exactly in Python or the exported CSV
            # cells carry wrong scores. The ``project_version__*`` joins
            # (name, version, avg_eval_score) would become a separate PG
            # ``ProjectVersion.objects.filter(id__in=).values(...)`` step
            # and zip-by-pv_id in Python.
            # Build the base query with all necessary annotations
            base_query = ObservationSpan.objects.filter(project=project)

            if project_version_ids:
                base_query = base_query.filter(
                    project_version_id__in=project_version_ids
                )

            base_query = base_query.values("project_version_id").annotate(
                run_name=Concat(
                    F("project_version__name"),
                    Value(" - "),
                    F("project_version__version"),
                    output_field=CharField(),
                ),
                version=F("project_version__version"),
                avg_eval_score=F("project_version__avg_eval_score"),
                row_avg_latency_ms=Coalesce(
                    Round(
                        Avg(Case(When(parent_span_id__isnull=True, then="latency_ms"))),
                        2,
                    ),
                    0.0,
                ),
                row_avg_cost=Coalesce(
                    Round(Avg("cost", output_field=FloatField()), 6),
                    0.0,
                ),
            )

            # Get all eval configs from the project version
            eval_configs = CustomEvalConfig.objects.filter(
                id__in=EvalLogger.objects.filter(observation_span__project=project)
                .values("custom_eval_config_id")
                .distinct(),
                deleted=False,
            ).select_related("eval_template")

            # Each rollup is a set of correlated subqueries. They are collected
            # here and attached only to the runs of the requested page.
            rollups: dict[str, Case] = {}

            # Add a rollup for each eval metric dynamically
            for config in eval_configs:
                choices = (
                    config.eval_template.choices
                    if config.eval_template.choices
                    else None
                )

                metric_subquery = (
                    EvalLogger.objects.filter(
                        trace__project_version_id=OuterRef("project_version_id"),
                        custom_eval_config_id=config.id,
                    )
                    .exclude(Q(output_str="ERROR") | Q(error=True))
                    .values("custom_eval_config_id")
                    .annotate(
                        float_score=Round(Avg("output_float") * 100, 2),
                        bool_score=Round(
                            Avg(
                                Case(
                                    When(output_bool=True, then=100),
                                    When(output_bool=False, then=0),
                                    default=None,
                                    output_field=FloatField(),
                                )
                            ),
                            2,
                        ),
                        str_list_score=JSONObject(
                            **{
                                f"{value}": JSONObject(
                                    score=Round(
                                        100.0
                                        * Count(
                                            Case(
                                                When(
                                                    output_str_list__contains=[value],
                                                    then=1,
                                                ),
                                                default=None,
                                                output_field=IntegerField(),
                                            )
                                        )
                                        / Count("output_str_list"),
                                        2,
                                    )
                                )
                                for value in choices or []
                            }
                        ),
                    )
                    .values("float_score", "bool_score", "str_list_score")[:1]
                )

                rollups.update(
                    {
                        f"metric_{config.id}": Case(
                            When(
                                Exists(
                                    EvalLogger.objects.filter(
                                        trace__project_version_id=OuterRef(
                                            "project_version_id"
                                        ),
                                        custom_eval_config_id=config.id,
                                        output_float__isnull=False,
                                    )
                                ),
                                then=JSONObject(
                                    score=Subquery(
                                        metric_subquery.values("float_score")
                                    )
                                ),
                            ),
                            When(
                                Exists(
                                    EvalLogger.objects.filter(
                                        trace__project_version_id=OuterRef(
                                            "project_version_id"
                                        ),
                                        custom_eval_config_id=config.id,
                                        output_bool__in=[True, False],
                                    )
                                ),
                                then=JSONObject(
                                    score=Subquery(metric_subquery.values("bool_score"))
                                ),
                            ),
                            When(
                                Exists(
                                    EvalLogger.objects.filter(
                                        trace__project_version_id=OuterRef(
                                            "project_version_id"
                                        ),
                                        custom_eval_config_id=config.id,
                                        output_str_list__isnull=False,
                                    )
                                ),
                                then=Subquery(metric_subquery.values("str_list_score")),
                            ),
                            default=None,
                            output_field=JSONField(),
                        )
                    }
                )

            # Add Avg Annotations
            annotation_labels = AnnotationsLabels.objects.filter(project=project)
            annotation_labels = annotation_labels.exclude(
                type=AnnotationTypeChoices.TEXT.value
            )

            parsed_choices = []
            for label in annotation_labels:
                if label.type == AnnotationTypeChoices.CATEGORICAL.value:
                    parsed_choices = [
                        option["label"] for option in label.settings["options"]
                    ]

                score_base_filter = {
                    "observation_span__project_version_id": OuterRef(
                        "project_version_id"
                    ),
                    "label_id": label.id,
                    "organization": request_organization,
                    "deleted": False,
                }

                # Project version annotation rollup. Reads from the unified
                # ``Score`` model — the JSON paths (``value__value``,
                # ``value__selected__contains``) match Score.value's schema.
                # Pre-deprecation this queried ``TraceAnnotation`` (whose
                # value lives in typed columns ``annotation_value_float``
                # etc.), so those JSON paths returned no rows. Swapping to
                # Score makes the query correct.
                metric_subquery = (
                    Score.objects.filter(
                        observation_span__project_version_id=OuterRef(
                            "project_version_id"
                        ),
                        label_id=label.id,
                        observation_span__project__organization=request_organization,
                        deleted=False,
                    )
                    .values("label_id")
                    .annotate(
                        # Score stores numeric labels as ``{"value": <float>}``
                        # but STAR labels as ``{"rating": <float>}`` (see
                        # tracer/views/annotation.py:_to_score_value).
                        # Coalesce both so star ratings show up in rollups.
                        annotation_float_score=Round(
                            Avg(
                                Coalesce(
                                    Cast(
                                        KeyTextTransform("value", "value"),
                                        FloatField(),
                                    ),
                                    Cast(
                                        KeyTextTransform("rating", "value"),
                                        FloatField(),
                                    ),
                                )
                            ),
                            2,
                        ),
                        annotation_bool_score=Round(
                            Avg(
                                Case(
                                    When(value__value="up", then=100),
                                    When(value__value="down", then=0),
                                    default=None,
                                    output_field=FloatField(),
                                )
                            ),
                            2,
                        ),
                        annotation_str_list_score=JSONObject(
                            **{
                                f"{value}": JSONObject(
                                    score=Round(
                                        100.0
                                        * Count(
                                            Case(
                                                When(
                                                    value__selected__contains=[value],
                                                    then=1,
                                                ),
                                                default=None,
                                                output_field=IntegerField(),
                                            )
                                        )
                                        / Count(
                                            "id",
                                            filter=~Q(value__selected__isnull=True),
                                        ),
                                        2,
                                    )
                                )
                                for value in parsed_choices or []
                            }
                        ),
                    )
                    .values(
                        "annotation_float_score",
                        "annotation_bool_score",
                        "annotation_str_list_score",
                    )[:1]
                )

                rollups.update(
                    {
                        f"annotation_{label.id}": Case(
                            When(
                                Exists(
                                    Score.objects.filter(
                                        **score_base_filter,
                                    )
                                    # Numeric stores ``{value: float}``; STAR
                                    # stores ``{rating: float}``. Existence
                                    # check accepts either path so star
                                    # ratings aren't filtered out.
                                    .filter(
                                        Q(value__value__isnull=False)
                                        | Q(value__rating__isnull=False)
                                    )
                                    .filter(
                                        label__type__in=[
                                            AnnotationTypeChoices.NUMERIC.value,
                                            AnnotationTypeChoices.STAR.value,
                                        ],
                                    )
                                ),
                                then=JSONObject(
                                    score=Subquery(
                                        metric_subquery.values("annotation_float_score")
                                    )
                                ),
                            ),
                            When(
                                Exists(
                                    Score.objects.filter(
                                        **score_base_filter,
                                    )
                                    .exclude(value__value__isnull=True)
                                    .filter(
                                        label__type=AnnotationTypeChoices.THUMBS_UP_DOWN.value,
                                    )
                                ),
                                then=JSONObject(
                                    score=Subquery(
                                        metric_subquery.values("annotation_bool_score")
                                    )
                                ),
                            ),
                            When(
                                Exists(
                                    Score.objects.filter(
                                        **score_base_filter,
                                    ).exclude(value__selected__isnull=True)
                                ),
                                then=Subquery(
                                    metric_subquery.values("annotation_str_list_score")
                                ),
                            ),
                            default=None,
                            output_field=JSONField(),
                        )
                    }
                )

            # Apply filters. Rank lives in the winner config and not in a database
            # column, so its filters are applied to the ordered run ids below.
            rank_filters = []
            filter_params = []
            for filter_param in validated_data.get("filters", []):
                if filter_param.get("column_id") == "rank":
                    rank_filters.append(filter_param)
                else:
                    filter_params.append(filter_param)
            combined_filter_conditions = Q()
            if filter_params:
                # System metrics filters
                system_filter_conditions = (
                    FilterEngine.get_filter_conditions_for_system_metrics(filter_params)
                )
                if system_filter_conditions.children:
                    combined_filter_conditions &= system_filter_conditions

                # Separate annotation filters from eval filters since
                # annotations are JSON objects
                annotation_col_types = {"ANNOTATION"}
                annotation_column_ids = {"my_annotations", "annotator"}
                non_annotation_filters = [
                    f
                    for f in filter_params
                    if (f.get("filter_config") or {}).get("col_type")
                    not in annotation_col_types
                    and f.get("column_id") not in annotation_column_ids
                ]

                # Eval metric filters (excluding annotation filters)
                eval_filter_conditions = (
                    FilterEngine.get_filter_conditions_for_non_system_metrics(
                        non_annotation_filters
                    )
                )
                if eval_filter_conditions.children:
                    combined_filter_conditions &= eval_filter_conditions

                # Annotation filters (score, annotator, my_annotations)
                annotation_filter_conditions, extra_annotations = (
                    FilterEngine.get_filter_conditions_for_voice_call_annotations(
                        filter_params,
                        user_id=request.user.id,
                        span_filter_kwargs={
                            "observation_span__project_version_id": OuterRef(
                                "project_version_id"
                            )
                        },
                    )
                )
                if extra_annotations:
                    base_query = base_query.annotate(**extra_annotations)
                if annotation_filter_conditions.children:
                    combined_filter_conditions &= annotation_filter_conditions

            # Apply sorting
            sort_params = validated_data.get("sort_params", [])
            sort_conditions = []
            rank_directions = []
            if sort_params:
                for sort_param in sort_params:
                    column_id = str(sort_param.get("column_id"))
                    direction = sort_param.get("direction", "asc")
                    col_type = sort_param.get("col_type", ColType.EVAL_METRIC.value)

                    if column_id in [
                        "avg_latency",
                        "avg_cost",
                        "run_name",
                        "avgLatency",
                        "avgCost",
                        "runName",
                    ]:
                        map = {
                            "avg_latency": "row_avg_latency_ms",
                            "avg_cost": "row_avg_cost",
                            "run_name": "run_name",
                            "avgLatency": "row_avg_latency_ms",
                            "avgCost": "row_avg_cost",
                            "runName": "run_name",
                        }
                        sort_field = (
                            f"{'-' if direction == 'desc' else ''}{map[column_id]}"
                        )
                        sort_conditions.append(sort_field)
                        logger.debug(f"System metric sort field: {sort_field}")

                    elif column_id == "rank":
                        rank_directions.append(direction)

                    else:
                        if _sort_rollup_name(column_id, col_type) not in rollups:
                            return self._gm.bad_request(
                                {"sort_params": [f"Unknown sort column: {column_id}"]}
                            )

                        if "**" in column_id:
                            # Handle metric choice sorting (e.g., metric_123**choice)
                            parts = column_id.split("**")
                            if len(parts) == 2:
                                metric_id, choice = parts
                                if col_type == ColType.EVAL_METRIC.value:
                                    metric_column_id = (
                                        f"metric_{metric_id}__{choice}__score"
                                    )
                                elif col_type == ColType.ANNOTATION_RUNS.value:
                                    metric_column_id = (
                                        f"annotation_{metric_id}__{choice}__score"
                                    )
                                else:
                                    continue

                                if metric_column_id:
                                    sort_field = f"{'-' if direction == 'desc' else ''}{metric_column_id}"
                                    sort_conditions.append(sort_field)
                                    logger.debug(
                                        f"Metric choice sort field: {sort_field}"
                                    )
                            continue

                        metric_column_id = None
                        if col_type == ColType.EVAL_METRIC.value:
                            metric_column_id = f"metric_{column_id}__score"
                        elif col_type == ColType.ANNOTATION_RUNS.value:
                            metric_column_id = f"annotation_{column_id}__score"
                        elif col_type == ColType.ANNOTATION.value:
                            metric_column_id = f"annotation_{column_id}"

                        if metric_column_id:
                            if direction == "desc":
                                sort_field = f"{metric_column_id}"
                            else:
                                sort_field = f"-{metric_column_id}"
                            sort_conditions.append(sort_field)
                            logger.debug(f"Metric sort field: {sort_field}")

                if sort_conditions:
                    logger.debug(f"Final sort conditions: {sort_conditions}")

            # Choosing the page needs only the rollups a filter or a sort reads.
            referenced = _referenced_fields(combined_filter_conditions) | {
                condition.removeprefix("-").split(LOOKUP_SEP)[0]
                for condition in sort_conditions
            }
            base_query = base_query.annotate(
                **{
                    name: rollups.pop(name)
                    for name in list(rollups)
                    if name in referenced
                }
            )
            if combined_filter_conditions.children:
                base_query = base_query.filter(combined_filter_conditions)

            # Get winner config
            winner_config = {}
            project_version_winner = (
                ProjectVersionWinner.objects.filter(project=project)
                .order_by("-created_at")
                .first()
            )
            if project_version_winner:
                winner_config = project_version_winner.version_mapper

            # Apply pagination
            page_number, page_size = _parse_zero_based_pagination(
                self.request.query_params.get("page_number"),
                self.request.query_params.get("page_size"),
                default_page_size=30,
                max_page_size=MAX_PAGE_SIZE,
            )
            start = page_number * page_size
            end = start + page_size

            # The run id settles ties, so pages neither repeat nor skip a run.
            page_query = base_query.order_by(*sort_conditions, "project_version_id")
            run_rows = page_query.values("project_version_id")
            if rank_filters or rank_directions:
                # Rank decides which runs a page holds, so every selected run is
                # ranked ahead of the slice. The other sorts order equal ranks.
                ranked_rows = _filter_and_sort_by_rank(
                    run_rows, winner_config, rank_filters, rank_directions
                )
                page_rows: Iterable[Mapping[str, Any]] = ranked_rows[start:end]
            else:
                page_rows = list(run_rows[start:end])
            page_ids = [row["project_version_id"] for row in page_rows]

            # The filters stay on: one on a span column also decides which spans
            # the averages cover.
            run_query = base_query.filter(_run_ids_q(page_ids)).annotate(**rollups)
            # The query is grouped with values(), so each row is a dict.
            run_values = cast(Iterable[dict[str, Any]], run_query)
            rows_by_id = {row["project_version_id"]: row for row in run_values}
            results = [
                rows_by_id[run_id] for run_id in page_ids if run_id in rows_by_id
            ]

            # Process results into final format
            table_data = []
            for result in results:
                version_id = str(result["project_version_id"])
                row = {
                    "id": version_id,
                    "rank": _run_rank(winner_config, version_id),
                    "avg_cost": result["row_avg_cost"],
                    "avg_latency": result["row_avg_latency_ms"],
                    "run_name": result["run_name"],
                }

                # Add eval metrics from annotated fields
                for config in eval_configs:
                    data = result.get(f"metric_{config.id}")

                    if data and "score" in data:
                        row[str(config.name)] = data["score"]
                    elif data:
                        for key, value in data.items():
                            row[str(config.name) + " ( " + key + " )"] = value.get(
                                "score"
                            )

                for label in annotation_labels:
                    data = result.get(f"annotation_{label.id}", None)
                    if data and "score" in data:
                        row[str(label.name)] = data["score"]
                    elif data:
                        for key, value in data.items():
                            row[str(label.name) + " ( " + key + " )"] = value["score"]

                table_data.append(row)

            df = pd.DataFrame(table_data).map(escape_csv_formula)
            df.columns = [escape_csv_formula(column) for column in df.columns]

            # Convert to CSV buffer
            buffer = io.BytesIO()
            df.to_csv(buffer, index=False, encoding="utf-8")
            buffer.seek(0)

            # Create the response with the file
            filename = f"{project.name or 'project'}.csv"
            response = FileResponse(
                buffer, as_attachment=True, filename=filename, content_type="text/csv"
            )

            return response

        except Exception as e:
            logger.exception(f"Error in fetching the export data: {str(e)}")
            return self._gm.bad_request(
                f"Error getting export data: {get_error_message('FAILED_TO_GET_EXPORT_DATA')}"
            )

    @action(detail=False, methods=["post"])
    def delete_runs(self, request, *args, **kwargs):
        project_version_ids = self.request.data.get("ids", [])

        try:
            request_organization = _get_request_organization(self.request)
            if request_organization is None:
                project_versions = ProjectVersion.objects.none()
            else:
                project_versions = ProjectVersion.objects.filter(
                    _project_workspace_scope_q(self.request),
                    id__in=project_version_ids,
                    project__organization=request_organization,
                    project__deleted=False,
                )
            deleted_ids = _soft_delete_project_version_tree(project_versions)

            return self._gm.success_response(
                {
                    "message": "Successfully deleted project versions",
                    "deleted_ids": deleted_ids,
                }
            )
        except Exception as e:
            logger.exception(f"Error in deleting project version: {str(e)}")

            return self._gm.bad_request(
                f"Error deleting project versions: {get_error_message('ERROR_DELETING_PROJECT_VERSION')}"
            )

    @action(detail=False, methods=["post"])
    def update_project_version_config(self, request, *args, **kwargs):
        try:
            project_version_id = self.request.data.get("project_version_id")
            visibility = self.request.data.get("visibility", {})
            request_organization = _get_request_organization(self.request)
            if request_organization is None:
                return self._gm.bad_request("Project version not found")
            try:
                project_version = ProjectVersion.objects.get(
                    _project_workspace_scope_q(self.request),
                    id=project_version_id,
                    project__organization=request_organization,
                    project__deleted=False,
                )
            except ProjectVersion.DoesNotExist:
                return self._gm.bad_request("Project version not found")

            config = project_version.config

            for key, value in visibility.items():
                config_entry = next(
                    (item for item in config if item.get("id") == key), None
                )
                if config_entry:
                    config_entry["is_visible"] = value

            project_version.config = config
            project_version.save()

            return self._gm.success_response({"project_version_id": project_version.id})
        except Exception as e:
            logger.exception(f"Error in updating project version config: {str(e)}")

            return self._gm.bad_request(
                f"Error updating project version config: {get_error_message('ERROR_UPDATING_PROJECT_VERSION_CONFIG')}"
            )

    @action(detail=False, methods=["get"])
    @uses_db(
        DATABASE_FOR_PROJECT_VERSION_IDS,
        feature_key="feature:project_version_ids",
    )
    def get_project_version_ids(self, request, *args, **kwargs):
        try:
            # KNOWN PERF BUG (independent of routing): this paginates in
            # memory after serializing the entire queryset. Worth fixing
            # separately to push pagination down to SQL.
            queryset = self.get_queryset().using(DATABASE_FOR_PROJECT_VERSION_IDS)
            serializer = self.get_serializer(queryset, many=True)

            project_version_ids = [
                {"id": project_version["id"], "name": project_version["name"]}
                for project_version in serializer.data
            ]

            page_number, page_size = _parse_zero_based_pagination(
                self.request.query_params.get("page_number"),
                self.request.query_params.get("page_size"),
                default_page_size=30,
            )
            start = page_number * page_size
            end = start + page_size
            total = len(project_version_ids)

            project_version_ids = project_version_ids[start:end]
            return self._gm.success_response(
                {
                    "project_version_ids": project_version_ids,
                    "count": total,
                    "next": end < total,
                }
            )
        except Exception as e:
            logger.exception(f"Error in fetching project version ids: {str(e)}")

            return self._gm.bad_request(
                f"Error getting project version ids: {get_error_message('ERROR_GETTING_PROJECT_VERSION_IDS')}"
            )

    @action(detail=False, methods=["post"])
    def add_annotations(self, request, *args, **kwargs):
        try:
            project_version_id = self.request.data.get("project_version_id")
            annotation_values = self.request.data.get("annotation_values")
            organization = _get_request_organization(self.request)
            if organization is None:
                return self._gm.bad_request("Project version not found")
            project_version = ProjectVersion.objects.get(
                _project_workspace_scope_q(self.request),
                id=project_version_id,
                project__organization=organization,
                project__deleted=False,
            )

            if not project_version:
                raise Exception("Project version id is required")

            # Labels may only come from the caller's organization and workspace.
            label_ids = None
            if isinstance(annotation_values, dict) and "labels" in annotation_values:
                label_ids = {str(label_id) for label_id in annotation_values["labels"]}
                found_labels = AnnotationsLabels.no_workspace_objects.filter(
                    _project_workspace_scope_q(self.request, project_prefix=""),
                    id__in=label_ids,
                    organization=organization,
                ).count()
                if found_labels != len(label_ids):
                    return self._gm.bad_request("Annotation label not found")

            curr_annotation = project_version.annotations

            if curr_annotation is None:
                if annotation_values is not None:
                    annotation_values["organization"] = organization
                    serializer = AnnotationProjectVersionMapperSerializer(
                        data=annotation_values
                    )
                    if serializer.is_valid():
                        annotation = serializer.save(organization=organization)
                    else:
                        return self._gm.bad_request(serializer.errors)
                else:
                    raise Exception("Annotation details are required")
            else:
                if not isinstance(annotation_values, dict):
                    raise Exception("Annotation details are required")
                if curr_annotation.organization_id != organization.id:
                    return self._gm.bad_request("Annotation not found")
                # Only the name and the label set can change here.
                if "name" in annotation_values:
                    curr_annotation.name = annotation_values["name"]
                if label_ids is not None:
                    curr_annotation.labels.set(label_ids)
                curr_annotation.save()
                annotation = curr_annotation

            project_version.annotations = annotation
            project_version.save()

            return self._gm.success_response({"annotation_id": annotation.id})
        except Exception as e:
            logger.exception(f"Error in updating/adding annotations: {str(e)}")

            return self._gm.bad_request(
                f"Error updating/adding annotations: {get_error_message('FAILED_TO_UPDATE_ANNOTATION')}"
            )

    @action(detail=False, methods=["get"])
    def get_run_insights(self, request, *args, **kwargs):
        try:
            project_version_id = self.request.query_params.get("project_version_id")

            if not project_version_id:
                raise Exception("Project version id is required")

            request_organization = _get_request_organization(self.request)
            if request_organization is None:
                return self._gm.bad_request("Project version not found")
            project_version = ProjectVersion.objects.get(
                _project_workspace_scope_q(self.request),
                id=project_version_id,
                project__organization=request_organization,
                project__deleted=False,
            )

            # Get trace IDs in a single query
            trace_ids = list(
                Trace.objects.filter(
                    project=project_version.project,
                    project_version=project_version,
                ).values_list("id", flat=True)
            )
            if not trace_ids:
                return self._gm.success_response(
                    {
                        "trace_ids": [],
                        "system_metrics": {"avg_latency_ms": 0, "avg_cost": 0},
                        "eval_metrics": {},
                        "avg_score": 0,
                    }
                )

            # One pass over the spans covers both the run-wide aggregate
            # (avg_latency/avg_cost/stddev/avg_tokens) and the per-span
            # outlier scan that used to issue two ORM queries. Python
            # ``statistics.pstdev`` matches Django's default ``StdDev``
            # (population, ``STDDEV_POP``) — see the per-variable comments
            # below. All metrics here are project-scoped via the
            # trace_ids pre-fetch above, which itself was filtered by
            # ``project=project_version.project``, so the org/workspace
            # gate is preserved through the trace_ids pre-step.
            trace_ids_str = [str(tid) for tid in trace_ids]
            # Pinned to the version's project: the same trace id can exist in
            # another project, whose spans must not enter these metrics.
            # Only scalar metrics are read here (latency, cost, tokens and the
            # parent/trace ids): no content and no trajectory pointer column
            # is projected and nothing is hydrated, so an items_v1 span whose
            # items are not readable yet cannot fail the run's insights.
            #
            # CH stores parent_span_id as non-nullable String (schema 001);
            # root spans have an empty string. Mirror the original
            # ``parent_span_id__isnull=True`` filter via ``== ""``.
            # Legacy ORM ``Avg(..., filter=Q(<col>__isnull=False))`` excludes
            # null rows from the mean denominator AND the variance, so we
            # filter null entries OUT of the input lists here. ``latency_ms``
            # is stored as non-nullable Int in CH (schema 001), so the
            # original PG ``filter=Q(parent_span_id__isnull=True)`` restricts
            # to root spans. The loop below uses
            # ``latency_ms is not None`` — codex wave-3 P3 noted this
            # accepts zero values (matching Django's Avg semantic; nulls
            # are excluded by IS NOT NULL, zero is a valid sample).
            root_latencies: list[int] = []
            costs_with_value: list[float] = []
            tokens_with_value: list[int] = []
            # Each trace's lowest and highest value, all the outlier scan needs.
            # A batch's spans are dropped once read, so a large run is never
            # held whole.
            latency_range: dict[str, tuple[float, float]] = {}
            cost_range: dict[str, tuple[float, float]] = {}
            with get_reader() as reader:
                for start in range(0, len(trace_ids_str), _INSIGHTS_TRACE_BATCH_SIZE):
                    for span in reader.scalar_metrics_by_trace_ids(
                        trace_ids_str[start : start + _INSIGHTS_TRACE_BATCH_SIZE],
                        project_id=str(project_version.project_id),
                    ):
                        if span.parent_span_id == "" and span.latency_ms is not None:
                            root_latencies.append(int(span.latency_ms))
                            if span.latency_ms:
                                _widen_range(
                                    latency_range, span.trace_id, span.latency_ms
                                )
                        if span.cost is not None:
                            costs_with_value.append(float(span.cost))
                            if span.cost:
                                _widen_range(
                                    cost_range, span.trace_id, float(span.cost)
                                )
                        if span.total_tokens is not None:
                            tokens_with_value.append(int(span.total_tokens))

            latency_mean = statistics.fmean(root_latencies) if root_latencies else 0
            # ``statistics.pstdev`` matches Django's default ``StdDev``,
            # which is **population** stddev (``STDDEV_POP``) — see
            # django/db/models/aggregates.py::StdDev.__init__ where
            # ``function = "STDDEV_SAMP" if sample else "STDDEV_POP"`` and
            # the call sites here used the bare ``StdDev(...)`` form
            # (sample=False default). ``statistics.pstdev`` returns 0 for
            # n<2 without raising, so the explicit ``if root_latencies else
            # 0`` guard stays only to preserve the downstream divide-by-
            # zero protection at the z-score sites.
            latency_std = statistics.pstdev(root_latencies) if root_latencies else 0
            cost_mean = (
                round(statistics.fmean(costs_with_value), 6) if costs_with_value else 0
            )
            cost_std = statistics.pstdev(costs_with_value) if costs_with_value else 0
            avg_tokens = (
                round(statistics.fmean(tokens_with_value), 2)
                if tokens_with_value
                else 0
            )

            # Identify outliers across all spans (root + non-root for cost,
            # root-only for latency — matches the legacy
            # ``parent_span_id__isnull=True`` latency predicate).
            latency_failed_trace_ids = _outlier_trace_ids(
                latency_range, latency_mean, latency_std
            )
            cost_failed_trace_ids = _outlier_trace_ids(cost_range, cost_mean, cost_std)

            # Eval Metrics - Optimize with aggregation

            rows = SQL_query_handler.evals_insight_query(project_version_id)
            eval_metrics = {}
            for row in rows:
                try:
                    if row is None or len(row) == 0:
                        continue

                    custom_eval_config_id = str(row[0])
                    custom_eval_config_name = row[1]
                    row[2]
                    total_count = row[3]
                    avg_float_score = row[4] * 100 if row[4] is not None else row[4]
                    avg_bool_fail_score = row[5] * 100 if row[5] is not None else row[5]
                    avg_bool_pass_score = row[6] * 100 if row[6] is not None else row[6]
                    total_errors_count = row[8]

                    try:
                        str_list_score = (
                            ast.literal_eval(row[7]) if row[7] is not None else row[7]
                        )
                    except ValueError as e:
                        str_list_score = row[7]
                        logger.exception(
                            f"Value Error in parsing str list score: {str(e)} | {row = }"
                        )
                    except Exception as e:
                        logger.exception(
                            f"Error in parsing str list score: {str(e)} | {row = }"
                        )
                        raise Exception(  # noqa: B904
                            f"Error in parsing str list score: {str(e)} | {row = }"
                        )

                    try:
                        failed_trace_ids = (
                            ast.literal_eval(row[9]) if row[9] is not None else row[9]
                        )
                    except ValueError as e:
                        failed_trace_ids = row[9]
                        logger.exception(
                            f"Value Error in parsing failed trace ids: {str(e)} | {row = }"
                        )
                    except Exception as e:
                        logger.exception(
                            f"Error in parsing failed trace ids: {str(e)} | {row = }"
                        )
                        raise Exception(  # noqa: B904
                            f"Error in parsing failed trace ids: {str(e)} | {row = }"
                        )

                    eval_type = "bool"
                    if avg_float_score is not None:
                        eval_type = "float"
                    elif str_list_score is not None:
                        eval_type = "str_list"

                    parsed_error_message = None
                    if total_errors_count is not None and total_errors_count > 0:
                        eval_logger_error = (
                            EvalLogger.objects.filter(
                                trace__project_version_id=project_version_id,
                                custom_eval_config_id=custom_eval_config_id,
                            )
                            .filter(Q(error=True) | Q(output_str="ERROR"))
                            .order_by("-created_at")
                            .first()
                        )

                        if eval_logger_error:
                            error_message = (
                                eval_logger_error.error_message
                                if eval_logger_error.error_message
                                else eval_logger_error.eval_explanation
                            )
                            parsed_error_message = (
                                get_specific_error_message(error_message)
                                if error_message is not None
                                else None
                            )

                    eval_metrics[custom_eval_config_id] = {
                        "name": custom_eval_config_name,
                        "total_count": total_count,
                        "avg_float_score": avg_float_score,
                        "avg_bool_fail_score": avg_bool_fail_score,
                        "avg_bool_pass_score": avg_bool_pass_score,
                        "str_list_score": str_list_score,
                        "total_errors_count": total_errors_count,
                        "failed_trace_ids": failed_trace_ids,
                        "eval_type": eval_type,
                        "error_message": parsed_error_message,
                    }
                except Exception as e:
                    logger.exception(
                        f"Error in parsing eval metrics: {str(e)} with row: {row}"
                    )
                    continue

            # Add system metric failures
            eval_metrics["failed_latency"] = {
                "failed_trace_ids": list(latency_failed_trace_ids),
                "failed_trace_count": len(latency_failed_trace_ids),
                "name": "Abnormal High Latency Detected",
            }

            eval_metrics["failed_cost"] = {
                "failed_trace_ids": list(cost_failed_trace_ids),
                "failed_trace_count": len(cost_failed_trace_ids),
                "name": "Abnormal High cost",
            }

            return self._gm.success_response(
                {
                    "trace_ids": list(trace_ids),
                    "system_metrics": {
                        "avg_latency_ms": latency_mean or 0,
                        "avg_cost": cost_mean or 0,
                        "avg_tokens": avg_tokens or 0,
                    },
                    "eval_metrics": eval_metrics,
                }
            )

        except Exception as e:
            logger.exception(f"Error in fetching run insights: {str(e)}")

            return self._gm.bad_request(
                f"Error getting run insights: {get_error_message('ERROR_GETTING_RUN_INSIGHTS')}"
            )

    @action(detail=False, methods=["get"])
    def list_runs(self, request, *args, **kwargs):
        """
        Get a paginated list of all projects for the organization.
        """
        try:
            query_serializer = ProjectVersionRunsQuerySerializer(
                data=request.query_params
            )
            if not query_serializer.is_valid():
                return self._gm.bad_request(query_serializer.errors)
            query_data = query_serializer.validated_data
            project_id = str(query_data["project_id"])

            request_organization = _get_request_organization(request)
            if request_organization is None:
                return self._gm.bad_request("Project not found")

            # Get project and validate access
            try:
                project = Project.objects.get(
                    _project_workspace_scope_q(request, project_prefix=""),
                    id=project_id,
                    organization=request_organization,
                    deleted=False,
                )
            except Project.DoesNotExist:
                return self._gm.bad_request("Project not found")

            # Get configuration objects once
            eval_configs = list(
                CustomEvalConfig.objects.filter(
                    id__in=EvalLogger.objects.filter(observation_span__project=project)
                    .values("custom_eval_config_id")
                    .distinct(),
                    deleted=False,
                ).select_related("eval_template")
            )

            annotation_labels = list(
                AnnotationsLabels.objects.filter(project=project).exclude(
                    type=AnnotationTypeChoices.TEXT.value
                )
            )

            # Build project config
            project_config = get_default_project_version_config()
            project_config = update_column_config_based_on_eval_config(
                project_config, eval_configs
            )
            project_config = update_run_column_config_based_on_annotations(
                project_config, annotation_labels
            )

            # CH25-TODO(wave-3): ``per_project_version_metric_aggregate``
            # (wave-3 commit 93c5c415f) now exists. Deferral rationale
            # matches the winner rollup above (see CH25-TODO at ~208):
            # reproducing the metric_<config.id> JSON shape with the same
            # float/bool/str_list discrimination in Python is the cross-
            # cutting refactor. The ``project_version__deleted`` PG gate
            # would become a pre-step:
            #   pv_ids = list(ProjectVersion.objects.filter(
            #       Q(deleted=False) | Q(deleted=None),
            #       project=project,
            #   ).values_list("id", flat=True))
            # …then per_project_version_metric_aggregate(pv_ids). Deferred
            # together with the other 2 sites.
            # Build the base query with system metrics
            base_query = (
                ObservationSpan.objects.filter(
                    Q(project_version__deleted=False)
                    | Q(project_version__deleted=None),
                    project=project,
                )
                .values("project_version_id")
                .annotate(
                    run_name=Concat(
                        F("project_version__name"),
                        Value(" - "),
                        F("project_version__version"),
                        output_field=CharField(),
                    ),
                    version=F("project_version__version"),
                    avg_eval_score=F("project_version__avg_eval_score"),
                    row_avg_latency_ms=Coalesce(
                        Round(
                            Avg(
                                Case(
                                    When(parent_span_id__isnull=True, then="latency_ms")
                                )
                            ),
                            2,
                        ),
                        0.0,
                    ),
                    row_avg_cost=Coalesce(
                        Round(Avg("cost", output_field=FloatField()), 6),
                        0.0,
                    ),
                )
            )

            # Add eval metric annotations
            for config in eval_configs:
                choices = (
                    config.eval_template.choices if config.eval_template.choices else []
                )

                metric_subquery = (
                    EvalLogger.objects.filter(
                        trace__project_version_id=OuterRef("project_version_id"),
                        custom_eval_config_id=config.id,
                    )
                    .exclude(Q(output_str="ERROR") | Q(error=True))
                    .values("custom_eval_config_id")
                    .annotate(
                        float_score=Round(Avg("output_float") * 100, 2),
                        bool_score=Round(
                            Avg(
                                Case(
                                    When(output_bool=True, then=100.0),
                                    When(output_bool=False, then=0.0),
                                    default=None,
                                    output_field=FloatField(),
                                )
                            ),
                            2,
                        ),
                        str_list_score=(
                            JSONObject(
                                **{
                                    f"{value}": JSONObject(
                                        score=Round(
                                            100.0
                                            * Count(
                                                Case(
                                                    When(
                                                        output_str_list__contains=[
                                                            value
                                                        ],
                                                        then=1,
                                                    ),
                                                    default=None,
                                                    output_field=IntegerField(),
                                                )
                                            )
                                            / Count("output_str_list"),
                                            2,
                                        )
                                    )
                                    for value in choices
                                }
                            )
                            if choices
                            else Value("{}", output_field=JSONField())
                        ),
                    )
                    .values("float_score", "bool_score", "str_list_score")[:1]
                )

                base_query = base_query.annotate(
                    **{
                        f"metric_{config.id}": Case(
                            When(
                                Exists(
                                    EvalLogger.objects.filter(
                                        trace__project_version_id=OuterRef(
                                            "project_version_id"
                                        ),
                                        custom_eval_config_id=config.id,
                                        output_float__isnull=False,
                                    )
                                ),
                                then=JSONObject(
                                    score=Subquery(
                                        metric_subquery.values("float_score")
                                    )
                                ),
                            ),
                            When(
                                Exists(
                                    EvalLogger.objects.filter(
                                        trace__project_version_id=OuterRef(
                                            "project_version_id"
                                        ),
                                        custom_eval_config_id=config.id,
                                        output_bool__in=[True, False],
                                    )
                                ),
                                then=JSONObject(
                                    score=Subquery(metric_subquery.values("bool_score"))
                                ),
                            ),
                            When(
                                Exists(
                                    EvalLogger.objects.filter(
                                        trace__project_version_id=OuterRef(
                                            "project_version_id"
                                        ),
                                        custom_eval_config_id=config.id,
                                        output_str_list__isnull=False,
                                    )
                                ),
                                then=Subquery(metric_subquery.values("str_list_score")),
                            ),
                            default=None,
                            output_field=JSONField(),
                        )
                    }
                )

            # Add annotation metric annotations
            for label in annotation_labels:
                parsed_choices = []
                if label.type == AnnotationTypeChoices.CATEGORICAL.value:
                    parsed_choices = [
                        option["label"] for option in label.settings.get("options", [])
                    ]

                score_base_filter = {
                    "observation_span__project_version_id": OuterRef(
                        "project_version_id"
                    ),
                    "label_id": label.id,
                    "organization": request_organization,
                    "deleted": False,
                }

                # Same Score-based rollup as the first metric_subquery —
                # see comment above for context.
                metric_subquery = (
                    Score.objects.filter(
                        observation_span__project_version_id=OuterRef(
                            "project_version_id"
                        ),
                        label_id=label.id,
                        observation_span__project__organization=request_organization,
                        deleted=False,
                    )
                    .values("label_id")
                    .annotate(
                        # Score stores numeric labels as ``{"value": <float>}``
                        # but STAR labels as ``{"rating": <float>}`` (see
                        # tracer/views/annotation.py:_to_score_value).
                        # Coalesce both so star ratings show up in rollups.
                        annotation_float_score=Round(
                            Avg(
                                Coalesce(
                                    Cast(
                                        KeyTextTransform("value", "value"),
                                        FloatField(),
                                    ),
                                    Cast(
                                        KeyTextTransform("rating", "value"),
                                        FloatField(),
                                    ),
                                )
                            ),
                            2,
                        ),
                        annotation_bool_score=Round(
                            Avg(
                                Case(
                                    When(value__value="up", then=100),
                                    When(value__value="down", then=0),
                                    default=None,
                                    output_field=FloatField(),
                                )
                            ),
                            2,
                        ),
                        annotation_str_list_score=(
                            JSONObject(
                                **{
                                    f"{value}": JSONObject(
                                        score=Round(
                                            100.0
                                            * Count(
                                                Case(
                                                    When(
                                                        value__selected__contains=[
                                                            value
                                                        ],
                                                        then=1,
                                                    ),
                                                    default=None,
                                                    output_field=IntegerField(),
                                                )
                                            )
                                            / Count(
                                                "id",
                                                filter=~Q(value__selected__isnull=True),
                                            ),
                                            2,
                                        )
                                    )
                                    for value in parsed_choices
                                }
                            )
                            if parsed_choices
                            else Value("{}", output_field=JSONField())
                        ),
                    )
                    .values(
                        "annotation_float_score",
                        "annotation_bool_score",
                        "annotation_str_list_score",
                    )[:1]
                )

                base_query = base_query.annotate(
                    **{
                        f"annotation_{label.id}": Case(
                            When(
                                Exists(
                                    Score.objects.filter(
                                        **score_base_filter,
                                    )
                                    # Numeric stores ``{value: float}``; STAR
                                    # stores ``{rating: float}``. Existence
                                    # check accepts either path so star
                                    # ratings aren't filtered out.
                                    .filter(
                                        Q(value__value__isnull=False)
                                        | Q(value__rating__isnull=False)
                                    )
                                    .filter(
                                        label__type__in=[
                                            AnnotationTypeChoices.NUMERIC.value,
                                            AnnotationTypeChoices.STAR.value,
                                        ],
                                    )
                                ),
                                then=JSONObject(
                                    score=Subquery(
                                        metric_subquery.values("annotation_float_score")
                                    )
                                ),
                            ),
                            When(
                                Exists(
                                    Score.objects.filter(
                                        **score_base_filter,
                                    )
                                    .exclude(value__value__isnull=True)
                                    .filter(
                                        label__type=AnnotationTypeChoices.THUMBS_UP_DOWN.value,
                                    )
                                ),
                                then=JSONObject(
                                    score=Subquery(
                                        metric_subquery.values("annotation_bool_score")
                                    )
                                ),
                            ),
                            When(
                                Exists(
                                    Score.objects.filter(
                                        **score_base_filter,
                                    ).exclude(value__selected__isnull=True)
                                ),
                                then=Subquery(
                                    metric_subquery.values("annotation_str_list_score")
                                ),
                            ),
                            default=None,
                            output_field=JSONField(),
                        )
                    }
                )

            # Apply filters at database level
            filter_params = query_data.get("filters", [])

            if filter_params:
                combined_filter_conditions = Q()

                # System metrics filters
                system_filter_conditions = (
                    FilterEngine.get_filter_conditions_for_system_metrics(filter_params)
                )
                if system_filter_conditions.children:
                    combined_filter_conditions &= system_filter_conditions

                # Separate annotation filters from eval filters since
                # annotations are JSON objects
                annotation_col_types = {"ANNOTATION"}
                annotation_column_ids = {"my_annotations", "annotator"}
                non_annotation_filters = [
                    f
                    for f in filter_params
                    if (f.get("filter_config") or {}).get("col_type")
                    not in annotation_col_types
                    and f.get("column_id") not in annotation_column_ids
                ]

                # Eval metric filters (excluding annotation filters)
                eval_filter_conditions = (
                    FilterEngine.get_filter_conditions_for_non_system_metrics(
                        non_annotation_filters
                    )
                )
                if eval_filter_conditions.children:
                    combined_filter_conditions &= eval_filter_conditions

                # Annotation filters (score, annotator, my_annotations)
                annotation_filter_conditions, extra_annotations = (
                    FilterEngine.get_filter_conditions_for_voice_call_annotations(
                        filter_params,
                        user_id=request.user.id,
                        span_filter_kwargs={
                            "observation_span__project_version_id": OuterRef(
                                "project_version_id"
                            )
                        },
                    )
                )
                if extra_annotations:
                    base_query = base_query.annotate(**extra_annotations)
                if annotation_filter_conditions.children:
                    combined_filter_conditions &= annotation_filter_conditions

                # Apply combined filters
                if combined_filter_conditions.children:
                    base_query = base_query.filter(combined_filter_conditions)

            # Apply sorting at database level
            sort_params = query_data.get("sort_params", [])
            sort_conditions = []
            post_process_sorts = []  # For sorts that need post-processing

            if sort_params:
                for sort_param in sort_params:
                    column_id = str(sort_param.get("column_id"))
                    direction = sort_param.get("direction", "asc")
                    col_type = sort_param.get("col_type", ColType.EVAL_METRIC.value)

                    if column_id in [
                        "avg_latency",
                        "avg_cost",
                        "run_name",
                        "avgLatency",
                        "avgCost",
                        "runName",
                    ]:
                        field_map = {
                            "avg_latency": "row_avg_latency_ms",
                            "avg_cost": "row_avg_cost",
                            "run_name": "run_name",
                            "avgLatency": "row_avg_latency_ms",
                            "avgCost": "row_avg_cost",
                            "runName": "run_name",
                        }
                        sort_field = f"{'-' if direction == 'desc' else ''}{field_map[column_id]}"
                        sort_conditions.append(sort_field)

                    elif column_id == "rank":
                        # Rank needs post-processing, add to post_process_sorts
                        post_process_sorts.append(sort_param)

                    elif column_id and "**" in column_id:
                        # Metric choice sorting - needs post-processing
                        post_process_sorts.append(sort_param)

                    elif column_id:
                        # Regular metric/annotation sorting
                        if col_type == ColType.EVAL_METRIC.value:
                            metric_column_id = f"metric_{column_id}__score"
                        elif col_type == ColType.ANNOTATION_RUNS.value:
                            metric_column_id = f"annotation_{column_id}__score"
                        elif col_type == ColType.ANNOTATION.value:
                            metric_column_id = f"annotation_{column_id}"
                        else:
                            continue

                        sort_field = (
                            f"{'-' if direction == 'desc' else ''}{metric_column_id}"
                        )
                        sort_conditions.append(sort_field)

            # Apply database-level sorting
            if sort_conditions:
                base_query = base_query.order_by(*sort_conditions)

            # Get winner config for rank calculation
            winner_config = {}
            winner_prop_config = {}
            project_version_winner = (
                ProjectVersionWinner.objects.filter(project=project)
                .order_by("-created_at")
                .first()
            )

            if project_version_winner:
                winner_config = project_version_winner.version_mapper
                winner_prop_config = project_version_winner.eval_config
                # Update project config to show rank column
                for col in project_config:
                    if hasattr(col, "get") and col.get("id") == "rank":
                        if hasattr(col, "__setitem__"):
                            col["is_visible"] = True
                        break

            # Get total count before pagination
            total_count = base_query.count()

            # Apply pagination
            page_number, page_size = _parse_zero_based_pagination(
                query_data.get("page_number"),
                query_data.get("page_size"),
                default_page_size=30,
            )
            start = page_number * page_size
            end = start + page_size

            # Get paginated results
            results = list(base_query[start:end])

            # Process results into final format
            table_data = []
            for result in results:
                version_id = str(result["project_version_id"])
                row = {
                    "id": version_id,
                    "score": (
                        round(result["avg_eval_score"], 2)
                        if result["avg_eval_score"]
                        else None
                    ),
                    "rank": (
                        winner_config.get(version_id, {}).get("rank", 0)
                        if winner_config
                        else 0
                    ),
                    "avg_cost": result["row_avg_cost"],
                    "avg_latency": result["row_avg_latency_ms"],
                    "run_name": result["run_name"],
                }

                # Add eval metrics from annotated fields
                for config in eval_configs:
                    data = result.get(f"metric_{config.id}")
                    if data and isinstance(data, dict):
                        if "score" in data:
                            row[str(config.id)] = round(data["score"], 2)
                        else:
                            # Handle choice-based metrics
                            for key, value in data.items():
                                if isinstance(value, dict) and "score" in value:
                                    row[f"{config.id}**{key}"] = round(
                                        value["score"], 2
                                    )

                # Add annotation metrics
                for label in annotation_labels:
                    data = result.get(f"annotation_{label.id}")
                    if data and isinstance(data, dict):
                        if "score" in data:
                            row[str(label.id)] = round(data["score"], 2)
                        else:
                            # Handle choice-based annotations
                            for key, value in data.items():
                                if isinstance(value, dict) and "score" in value:
                                    row[f"{label.id}**{key}"] = round(value["score"], 2)

                table_data.append(row)

            # Apply post-processing sorts (rank, metric choices)
            if post_process_sorts:
                for sort_param in post_process_sorts:
                    column_id = str(sort_param.get("column_id"))
                    direction = sort_param.get("direction", "asc")
                    reverse = direction == "desc"

                    if column_id == "rank":
                        table_data.sort(key=lambda x: x.get("rank", 0), reverse=reverse)
                    elif "**" in column_id:
                        table_data.sort(
                            key=lambda x: x.get(column_id, 0) if column_id in x else 0,
                            reverse=reverse,
                        )

            # Apply rank-based filters (post-processing)
            if filter_params:
                for filter_param in filter_params:
                    if filter_param.get("column_id") == "rank":
                        filter_engine = FilterEngine(table_data)
                        table_data = filter_engine.apply_filters([filter_param])

            response = {
                "column_config": project_config,
                "table": table_data,
                "metadata": {
                    "total_rows": total_count,
                },
                "project_version_winnner_config": winner_prop_config,
            }

            return self._gm.success_response(response)

        except Exception as e:
            logger.exception(f"Error in fetching the project version list: {str(e)}")
            return self._gm.bad_request(
                f"error fetching the project versions list {get_error_message('ERROR_FETCHING_PROJECT_VERSION')}"
            )
