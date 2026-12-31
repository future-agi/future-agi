import copy
import csv
import json
import math
import os
import re
import time
import traceback
import uuid
from collections.abc import Mapping, Sequence
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal
from functools import wraps
from types import SimpleNamespace
from typing import Any, Literal
from urllib.parse import urlencode

import structlog
from django.conf import settings as django_settings
from django.core.cache import cache
from django.db import DatabaseError, OperationalError, connection, models, transaction
from django.db.models import (
    Avg,
    Case,
    Count,
    Exists,
    F,
    Max,
    OuterRef,
    Prefetch,
    Q,
    Subquery,
    Sum,
    TextField,
    When,
    Window,
)
from django.db.models.functions import Cast, Coalesce, RowNumber
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from drf_yasg import openapi
from drf_yasg.utils import swagger_auto_schema
from rest_framework import status
from rest_framework.exceptions import NotFound
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.authentication import viewer_denied
from common.utils.page_limits import API_MAX_PAGE_SIZE, clamp_page_size
from model_hub.models.api_key import ApiKey
from model_hub.models.develop_dataset import Column, Row
from model_hub.models.evals_metric import EvalTemplate
from model_hub.selectors.error_localizer import (
    get_error_localizer_state_by_eval_config_for_calls,
    list_error_localizer_tasks_for_call_executions,
)
from model_hub.services.error_localizer_service import error_localizer_enabled
from model_hub.services.gateway_provider_keys import gateway_provider_connected
from model_hub.utils.eval_template_visibility import visible_eval_template_ids
from model_hub.utils.function_eval_params import (
    normalize_eval_runtime_config,
    params_with_defaults_for_response,
)
from model_hub.utils.workspace_scope import request_organization
from simulate.models import (
    AgentDefinition,
    CallExecution,
    CallLogEntry,
    ChatMessageModel,
    HostedHarnessJob,
    RunTest,
    Scenarios,
    SimulateEvalConfig,
    SimulatorAgent,
    TestExecution,
)
from simulate.models.agent_version import AgentVersion
from simulate.models.run_test import CreateCallExecution
from simulate.models.scenario_graph import ScenarioGraph
from simulate.models.scenarios import run_test_scenario_scope
from simulate.models.simulator_agent import run_test_simulator_agent_scope
from simulate.models.test_execution import (
    CallExecutionSnapshot,
    EvalExplanationSummaryStatus,
)
from simulate.selectors.debug_failures import (
    connected_call_count,
    current_optimiser,
    failing_call_count,
    has_debug_failures_analysis,
)
from simulate.selectors.run_cost import run_cost_summaries
from simulate.selectors.run_resume import status_reasons, unfinished_and_status_reasons
from simulate.selectors.runs import (
    planned_scenario_count,
    run_agent_versions,
    user_executions,
)
from simulate.serializers.harness_job import RunLimitRefusalSerializer
from simulate.serializers.requests.call_execution import (
    CallExecutionFilterSerializer,
    CallExecutionStatusUpdateSerializer,
)
from simulate.serializers.requests.run_test import (
    CreateRunTestSerializer,
    ExecuteRunTestSerializer,
    RunTestComponentsUpdateSerializer,
    RunTestFilterSerializer,
    UpdateRunTestSerializer,
)
from simulate.serializers.requests.run_test_evals import (
    AddEvalConfigsRequestSerializer,
    EvalConfigUpdateRequestSerializer,
    EvalSummaryComparisonFilterSerializer,
    EvalSummaryFilterSerializer,
    RunNewEvalsOnTestExecutionSerializer,
)
from simulate.serializers.requests.test_execution import (
    CallExecutionRerunSerializer,
)
from simulate.serializers.response.call_execution import (
    CallExecutionDeleteResponseSerializer,
    CallExecutionErrorLocalizerTasksResponseSerializer,
    CallExecutionErrorResponseSerializer,
    CallExecutionLogsResponseSerializer,
    ErrorLocalizerTaskResponseSerializer,
)
from simulate.serializers.response.run_test import (
    RunTestCallExecutionsResponseSerializer,
    RunTestErrorResponseSerializer,
    RunTestExecutionResponseSerializer,
    RunTestExecutionsResponseSerializer,
    RunTestListPaginatedResponseSerializer,
    RunTestMessageResponseSerializer,
    RunTestResponseSerializer,
    RunTestScenarioItemResponseSerializer,
    TestExecutionItemResponseSerializer,
)
from simulate.serializers.response.run_test_evals import (
    AddEvalConfigsResponseSerializer,
    DeleteEvalConfigResponseSerializer,
    EvalConfigStructureResponseSerializer,
    EvalConfigUpdateResponseSerializer,
    EvalErrorResponseSerializer,
    EvalSummaryComparisonResponseSerializer,
    EvalSummaryResponseSerializer,
    RunNewEvalsResponseSerializer,
)
from simulate.serializers.response.test_execution import (
    CancelTestExecutionResponseSerializer,
    ErrorResponseSerializer,
    ExecutionStatusOnlySerializer,
    RerunCallsResponseSerializer,
)
from simulate.serializers.run_test import (
    RunTestListAgentSerializer,
    RunTestListSummarySerializer,
    RunTestSerializer,
    harness_run_tests_context,
)
from simulate.serializers.test_execution import (
    AllActiveTestsSerializer,
    CallExecutionDetailSerializer,
    CallExecutionSerializer,
    CallExecutionSnapshotSerializer,
    EvalExplanationSummaryRefreshResponseSerializer,
    EvalExplanationSummaryResponseSerializer,
    ExecutionDetailQuerySerializer,
    OptimiserAnalysisRefreshResponseSerializer,
    OptimiserAnalysisResponseSerializer,
    PerformanceSummarySerializer,
    RunTestAnalyticsSerializer,
    RunTestKPIsResponseSerializer,
    TestExecutionAnalyticsSerializer,
    TestExecutionBulkDeleteResponseSerializer,
    TestExecutionBulkDeleteSerializer,
    TestExecutionColumnOrderResponseSerializer,
    TestExecutionColumnOrderSerializer,
    TestExecutionDebugAnalysisErrorSerializer,
    TestExecutionDetailResponseSerializer,
    TestExecutionListQuerySerializer,
    TestExecutionRerunResponseSerializer,
    TestExecutionRerunSerializer,
    TestExecutionSerializer,
    TestExecutionStatusSerializer,
)
from simulate.services.agent_definition import resolve_api_key_for_version
from simulate.services.agent_run_answers import compact_run
from simulate.services.call_provider import (
    call_agent_provider_expression,
    execution_agent_provider,
    public_provider_call_data,
)
from simulate.services.call_rerun import (
    EVAL_ONLY_CLAIM_KEY,
    call_snapshot,
    clear_call_for_rerun,
    closed_attempt_metadata,
    has_active_eval_only_claim,
    has_active_eval_only_rerun,
    has_newer_eval_stamp,
    hide_earlier_call_logs,
    new_eval_only_rerun_id,
    restore_eval_only_rerun_state,
    stage_eval_only_calls_locked,
)
from simulate.services.eval_analytics import kpi_eval_rows
from simulate.services.eval_config_edit import (
    HARNESS_RESULT_COLUMN,
    EvalConfigEditRefused,
    harness_column_refusal,
    has_own_mapping,
    keeps_own_mapping,
    resolve_eval_groups,
    resolve_eval_templates,
    update_eval_config,
    visible_eval_template_query,
)
from simulate.services.eval_result_store import (
    Replacement,
    question_definition,
)
from simulate.services.harness_cancel import stop_summaries
from simulate.services.harness_evals import (
    EvalSelectionRefused,
    effective_simulation_mapping,
    harness_artifact_level,
    is_harness_run_test,
    is_regrading_a_finished_harness_run,
    regrade_mapping,
    require_recording_if_mapped,
    runnable_eval_config_ids,
    with_hosted_call_context,
)
from simulate.services.harness_provider import call_usage_response
from simulate.services.harness_versioning.read import run_version_labels
from simulate.services.harness_workers import attempt_end
from simulate.services.regrade_snapshot import (
    GRADING_SNAPSHOT_KEY,
    build_grading_snapshot,
)
from simulate.services.run_limit_unit import (
    CallersCreditUnitMixin,
    credit_unit_context,
)
from simulate.services.run_outcome import hosted_receipt_outcomes, outcome_fields
from simulate.services.run_regrade import (
    NO_COMPLETED_CALL_MESSAGE,
    RegradeAlreadyRunning,
    RegradeDispatchFailed,
    RegradeEvalNotFound,
    RegradeNoCalls,
    RegradeNoCompletedCall,
    RegradeRefused,
    RegradeRunNotCompleted,
    RegradeStillFinishing,
    pend_evals,
    preflight_harness_regrade,
    regrade_run_evals,
    regrade_still_finishing,
)

# Import Temporal activities (using @temporal_activity drop-in decorator)
from simulate.services.run_reliability_v3 import (
    default_baseline_candidates,
    default_baselines,
    run_verdict_summaries,
)
from simulate.services.run_results_v3 import call_scenario_names
from simulate.services.run_results_v3_expressions import safe_json_float
from simulate.services.scoring_status import (
    summary_job_alive,
    summary_status_as_read,
)
from simulate.services.test_executor import (
    TestExecutor,
    build_eval_configs_map,
    run_new_evals_on_call_executions_task,
)
from simulate.tasks.eval_summary_tasks import run_eval_summary_task
from simulate.utils.agent_optimiser import (
    analysis_on_its_way,
    create_optimiser_run_for_test_execution,
    dispatch_optimiser_run,
    get_latest_optimiser_result,
    get_or_create_optimiser_for_test_execution,
    populate_optimiser_run_input,
)
from simulate.utils.baseline import resolve_baseline_id
from simulate.utils.csv_export import (
    escape_csv_cell_unless_plain,
    prepare_csv_cell,
)
from simulate.utils.eval_summary import (
    _build_template_statistics,
    _calculate_final_template_summaries,
    _get_completed_call_executions,
    _get_eval_configs_with_template,
    iter_live_eval_outputs,
)
from simulate.utils.owned_relations import (
    organization_default_workspace_id,
    with_owned_run_relation,
)
from simulate.utils.recording_visibility import (
    RECORDINGS_KEPT_CONTEXT_KEY,
    call_recording_source,
    call_recordings_kept,
    prime_recordings_kept,
    recording_urls_in,
    recordings_kept_context,
    recordings_kept_context_for_test_executions,
    run_test_recordings_kept,
    text_without_recordings,
    withhold_call_recordings,
    without_recordings,
    without_urls,
)
from simulate.utils.scenario_completeness import check_scenarios_incomplete
from simulate.utils.sql_query import (
    get_combined_call_executions_and_snapshots_count_query,
    get_combined_call_executions_and_snapshots_query,
    get_kpi_metrics_query,
)
from simulate.utils.test_execution_utils import (
    TestExecutionUtils,
    build_call_detail_page_context,
    collect_execution_eval_outputs,
    repair_execution_column_order,
    resolve_execution_agent_type,
    scenario_name_q,
    visible_transcripts_prefetch,
)
from simulate.views.scoping import run_test_workspace_filter
from tfc.ee_gates import strip_turing_from_config_options
from tfc.services.csv_export import wants_exact_csv_values
from tfc.settings import settings as app_settings
from tfc.settings.settings import VAPI_INDIAN_PHONE_NUMBER_ID
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_serializers import (
    ApiTextErrorResponseSerializer,
    EmptyRequestSerializer,
)
from tfc.utils.base_viewset import limit_to_readable_workspace
from tfc.utils.error_codes import get_error_message
from tfc.utils.general_methods import GeneralMethods
from tfc.utils.pagination import ExtendedPageNumberPagination
from tracer.models.replay_session import ReplaySession, ReplaySessionStep
from tracer.models.trace import Trace
from tracer.services.clickhouse.read_budget import ReadDeadline, ReadDeadlineExceeded
from tracer.services.clickhouse.span_attribute_lookups import (
    spans_by_eval_attribute_call_execution_ids,
)
from tracer.services.simulation_investigation import (
    SimulationInvestigationConflict,
    debug_failures_refusal,
    retire_call_investigations,
)

logger = structlog.get_logger(__name__)
_gm = GeneralMethods()

_RUN_TEST_LIST_WALL_MS = app_settings.INTERACTIVE_ANALYTICS_DEFAULT_WALL_MS
_RUN_TEST_READ_MAX_RESPONSE_UNITS = (
    app_settings.INTERACTIVE_READ_DEFAULT_MAX_RESPONSE_UNITS
)
RUN_CALL_EXECUTIONS_MAX_LIMIT = 500


class RunTestReadLimitExceeded(RuntimeError):
    """A finite simulation response is still too large to render interactively."""


class RunTestReadUnavailable(RuntimeError):
    """An inner compatibility view converted a read failure to HTTP 500."""


def _ensure_run_test_response_bounded(value):
    """Conservatively cap response-renderer work without encoding a second copy."""

    remaining = _RUN_TEST_READ_MAX_RESPONSE_UNITS
    stack = [value]
    while stack:
        item = stack.pop()
        if item is None or isinstance(item, bool):
            remaining -= 4
        elif isinstance(item, str):
            remaining -= 4 * len(item) + 2
        elif isinstance(item, int | float):
            remaining -= 32
        elif isinstance(item, dict):
            remaining -= 2 + 2 * len(item)
            for key, child in item.items():
                remaining -= 4 * len(str(key)) + 2
                stack.append(child)
        elif isinstance(item, list | tuple):
            remaining -= 2 + len(item)
            stack.extend(item)
        else:
            remaining -= 4 * len(str(item)) + 2
        if remaining < 0:
            raise RunTestReadLimitExceeded


def _filter_run_test_list(
    queryset: models.QuerySet[RunTest], query_data: dict[str, Any]
) -> models.QuerySet[RunTest]:
    simulation_type = query_data.get("simulation_type")
    if simulation_type:
        queryset = queryset.filter(source_type=simulation_type)
    prompt_template_id = query_data.get("prompt_template_id")
    if simulation_type == RunTest.SourceTypes.PROMPT and prompt_template_id:
        queryset = queryset.filter(prompt_template_id=prompt_template_id)

    if search := query_data.get("search", "").strip():
        pattern = rf"(?i){re.escape(search)}"
        queryset = queryset.filter(
            Q(name__regex=pattern) | Q(agent_definition__agent_name__regex=pattern)
        )

    if query_data.get("environment_runs"):
        queryset = queryset.filter(
            Exists(
                HostedHarnessJob.no_workspace_objects.filter(run_test_id=OuterRef("pk"))
            )
        )

    agent_type = query_data.get("agent_type")
    if agent_type is None:
        return queryset

    # Match agent_field_for_run at dispatch: pin, then active, then latest.
    active_first = models.Case(
        models.When(status=AgentVersion.StatusChoices.ACTIVE, then=0),
        default=1,
    )
    current_version = AgentVersion.objects.filter(
        agent_definition_id=OuterRef("agent_definition_id"),
    ).order_by(active_first, "-version_number")
    queryset = queryset.alias(
        run_snapshot=Coalesce(
            "agent_version__configuration_snapshot",
            Subquery(current_version.values("configuration_snapshot")[:1]),
        ),
    )
    from_definition = Q(
        run_snapshot__agent_type__isnull=True,
        agent_definition__agent_type=agent_type,
    )
    predicate = Q(
        source_type=RunTest.SourceTypes.AGENT_DEFINITION,
        agent_definition__isnull=False,
    ) & (Q(run_snapshot__agent_type=agent_type) | from_definition)
    if agent_type == AgentDefinition.AgentTypeChoices.TEXT:
        predicate |= Q(source_type=RunTest.SourceTypes.PROMPT)
    return queryset.filter(predicate)


def _readable_run_tests(request, organization):
    return limit_to_readable_workspace(
        RunTest.objects.filter(
            run_test_workspace_filter(request),
            organization=organization,
            deleted=False,
        ),
        request,
        organization=organization,
    )


def _default_workspace_id(request, organization):
    """The caller organization's default workspace id, for legacy relations.

    A caller in the default workspace already holds it; otherwise one lookup.
    """
    workspace = getattr(request, "workspace", None)
    if workspace is not None and getattr(workspace, "is_default", False):
        return workspace.pk
    return organization_default_workspace_id(getattr(organization, "pk", None))


def _run_test_read_queryset(queryset, *, default_workspace_id=None):
    """Attach every relation used by ``RunTestSerializer`` in bounded batches.

    The nested scenario serializer otherwise performs a row count, column
    lookup, and active-graph lookup for every scenario.  The nested agent
    serializer also asks for active/latest versions repeatedly.  A list page
    or one wide detail row must not turn those helpers into an N+1 request.
    ``default_workspace_id`` lets a default-workspace run keep a legacy
    simulator agent that has no workspace.
    """

    row_count_subquery = (
        Row.objects.filter(dataset=OuterRef("dataset"), deleted=False)
        .values("dataset")
        .annotate(count=Count("id"))
        .values("count")
    )
    scenario_queryset = (
        Scenarios.objects.select_related(
            "dataset",
            "simulator_agent",
            "agent_definition",
            "prompt_template",
            "prompt_version",
        )
        .annotate(_dataset_row_count=Subquery(row_count_subquery))
        .prefetch_related(
            Prefetch(
                "graphs",
                queryset=ScenarioGraph.objects.filter(is_active=True).order_by(
                    "-created_at"
                ),
                to_attr="_active_graphs",
            ),
            Prefetch(
                "dataset__column_set",
                queryset=Column.objects.filter(deleted=False).only(
                    "id", "dataset_id", "name", "data_type"
                ),
                to_attr="_run_test_columns",
            ),
        )
    )
    version_queryset = AgentVersion.objects.select_related("credentials").order_by(
        "-version_number"
    )
    eval_config_queryset = SimulateEvalConfig.objects.select_related(
        "eval_group", "eval_template"
    )
    # The simulator agent and the prompt version's owner come from the same
    # query, so the serializer's ownership checks read no row of their own.
    live_version = Q(prompt_version__deleted=False)
    queryset = with_owned_run_relation(
        queryset, "simulator_agent", default_workspace_id=default_workspace_id
    ).annotate(
        _prompt_version_organization_id=Case(
            When(
                live_version,
                then=F("prompt_version__original_template__organization_id"),
            ),
            default=None,
        ),
        _prompt_version_workspace_id=Case(
            When(
                live_version,
                then=F("prompt_version__original_template__workspace_id"),
            ),
            default=None,
        ),
    )
    return queryset.select_related(
        "agent_definition",
        "agent_definition__epoch_constraints_record",
        "agent_version",
        "agent_version__credentials",
        "simulator_agent",
        "prompt_template",
        "prompt_version",
    ).prefetch_related(
        Prefetch("scenarios", queryset=scenario_queryset),
        Prefetch("simulate_eval_configs", queryset=eval_config_queryset),
        Prefetch(
            "agent_definition__versions",
            queryset=version_queryset,
            to_attr="_prefetched_versions",
        ),
    )


def _run_test_response_data(run_test):
    """A run test this request just wrote, serialized the way detail GET reads it.

    Reloaded through ``_run_test_read_queryset`` so each eval's template comes
    in with the rest instead of one query per eval per field that shows it.
    The request has already found or created this row, so the reload is by id
    alone.
    """
    return RunTestSerializer(
        _run_test_read_queryset(
            RunTest.no_workspace_objects,
            default_workspace_id=organization_default_workspace_id(
                run_test.organization_id
            ),
        ).get(id=run_test.id)
    ).data


def _run_test_summary_queryset(queryset, *, default_workspace_id=None):
    """Load only relations and columns rendered by run-test list cards."""

    row_count_subquery = (
        Row.objects.filter(dataset=OuterRef("dataset"), deleted=False)
        .values("dataset")
        .annotate(count=Count("id"))
        .values("count")
    )
    scenario_queryset = Scenarios.objects.annotate(
        _dataset_row_count=Subquery(row_count_subquery)
    ).only(
        "id",
        "name",
        "description",
        "scenario_type",
        "dataset_id",
    )
    eval_config_queryset = SimulateEvalConfig.objects.select_related("eval_group").only(
        "id",
        "run_test_id",
        "name",
        "model",
        "status",
        "eval_group_id",
        "eval_group__name",
    )
    # The card's agent comes from the same query, and only where the agent
    # belongs to the run's own tenant.
    queryset = with_owned_run_relation(
        queryset,
        "agent_definition",
        fields=RunTestListAgentSerializer.Meta.fields,
        default_workspace_id=default_workspace_id,
    )
    return queryset.only(
        "id",
        "name",
        "source_type",
        "agent_definition_id",
        "created_at",
    ).prefetch_related(
        Prefetch("scenarios", queryset=scenario_queryset),
        Prefetch("simulate_eval_configs", queryset=eval_config_queryset),
    )


def _execute_run_test_list_query_with_deadline(
    deadline, execute, sql, params, many, context
):
    """Execute one PostgreSQL query under the shrinking request wall."""

    remaining_ms = deadline.remaining_ms(floor_ms=1)
    context["cursor"].cursor.execute(
        "SELECT set_config('statement_timeout', %s, true)",
        (f"{remaining_ms}ms",),
    )
    result = execute(sql, params, many, context)
    deadline.remaining_ms(floor_ms=1)
    return result


@contextmanager
def _bounded_run_test_list_transaction(deadline):
    """Apply one wall deadline to pagination, prefetch, and serialization."""

    transaction_started = False

    def execute_with_remaining_timeout(execute, sql, params, many, context):
        nonlocal transaction_started
        if not connection.in_atomic_block and not transaction_started:
            stack.enter_context(transaction.atomic())
            transaction_started = True
        return _execute_run_test_list_query_with_deadline(
            deadline, execute, sql, params, many, context
        )

    if connection.vendor != "postgresql":
        yield
        deadline.remaining_ms(floor_ms=1)
        return

    # Keep validation-only failures connection-free. The first real ORM query
    # opens the transaction, then every statement gets a shrinking SET LOCAL
    # timeout from the same action-owned deadline.
    with ExitStack() as stack:
        stack.enter_context(connection.execute_wrapper(execute_with_remaining_timeout))
        yield
        deadline.remaining_ms(floor_ms=1)


def _bounded_run_test_list_read(view_method):
    """Bound an entire run-test list action, including tenant scope reads."""

    @wraps(view_method)
    def wrapped(view, request, *args, **kwargs):
        deadline = ReadDeadline.start(_RUN_TEST_LIST_WALL_MS)
        try:
            with _bounded_run_test_list_transaction(deadline):
                response = view_method(view, request, *args, **kwargs)
                response_status = getattr(response, "status_code", 500)
                if response_status >= 500:
                    # Several retained views catch broad exceptions internally.
                    # Never let a swallowed PostgreSQL timeout or its private
                    # diagnostic escape as an untyped 500 from a bounded read.
                    raise RunTestReadUnavailable
                if response_status < 400:
                    _ensure_run_test_response_bounded(response.data)
            deadline.remaining_ms(floor_ms=1)
            return response
        except (
            ReadDeadlineExceeded,
            DatabaseError,
            RunTestReadLimitExceeded,
            RunTestReadUnavailable,
        ) as exc:
            logger.warning(
                "simulation.run_test_list_unavailable",
                error_type=type(exc).__name__,
            )
            return _gm.custom_error_response(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                "Simulations are temporarily unavailable. Please retry.",
                code="simulation_list_unavailable",
            )

    return wrapped


def _skipped_dataset_row_count(execution_metadata) -> int:
    """How many saved dataset rows a run skipped when it started, else 0."""
    count = (execution_metadata or {}).get("skipped_dataset_row_count")
    if isinstance(count, bool) or not isinstance(count, int) or count < 0:
        return 0
    return count


def _empty_call_log_summary(reason: str) -> dict:
    return {
        "total_entries": 0,
        "level_counts": {},
        "category_counts": {},
        "last_logged_at": None,
        "skipped_reason": reason,
    }


def _voice_sim_gate_response(user_organization, _gm):
    """Return a Response blocking voice simulation if it's not available in
    this deployment for this org, else None.

    Two layers:
      1. OSS gate (402, upgrade_required) — via tfc.ee_gates.
      2. Cloud/EE plan entitlement (`has_voice_sim`) — 403 on denial.
    """
    from tfc.ee_gates import voice_sim_gate_response

    return voice_sim_gate_response(user_organization)


def _soft_delete_run_test_eval_configs(run_test):
    SimulateEvalConfig.objects.filter(run_test=run_test, deleted=False).update(
        deleted=True,
        deleted_at=timezone.now(),
    )


def _environment_owned_refusal(gm, run_test):
    """A 409 while an environment owns the run test, else None. Deleting it would
    drop the environment's evals and hide its runs while it still accepts new ones.

    Only the authored parent counts: deleting an environment hides it but leaves
    its run jobs live, and those must not keep the run test undeletable."""
    from simulate.models import HostedHarnessJob

    owned = HostedHarnessJob.no_workspace_objects.filter(
        run_test_id=run_test.id, environment__isnull=True
    ).exists()
    if not owned:
        return None
    return gm.custom_error_response(
        status.HTTP_409_CONFLICT,
        "This run test belongs to an environment, so it can't be deleted."
        " Delete the environment instead.",
        code="run_test_in_use",
    )


class RecordingVerdictUnavailable(RuntimeError):
    """Whether a read's runs keep their call recordings could not be answered."""


def _recording_verdict(ask, *args):
    """``ask(*args)``, a lookup of whether runs keep their call recordings.

    Run in its own savepoint, so a lookup that fails leaves the request's
    transaction usable. Any error, a statement timeout included, raises
    ``RecordingVerdictUnavailable``; only the error's type is logged.
    """
    try:
        with transaction.atomic():
            return ask(*args)
    except Exception as exc:
        logger.warning("recording_verdict_unavailable", error_type=type(exc).__name__)
        raise RecordingVerdictUnavailable from None


def _recording_verdict_unavailable_response():
    """The answer of a call read whose runs' recordings could not be checked:
    it serves none of its calls, and no detail of the error."""
    return _gm.internal_server_error_response(
        "Call details are temporarily unavailable. Please retry."
    )


def _run_keeps_recordings(run_test_id) -> bool:
    """Whether a run test keeps its calls' recordings, for a read that leaves
    them out itself.

    Only an answer of ``True`` keeps them. ``False`` where that cannot be
    answered (no run test, an error or a statement timeout), so the read
    serves them withheld.
    """
    if not run_test_id:
        return False
    try:
        return _recording_verdict(run_test_recordings_kept, run_test_id) is True
    except RecordingVerdictUnavailable:
        return False


def _withhold_row_recordings(row: dict, *recording_sources) -> dict:
    """``row``, a served call or snapshot of a run that keeps no recordings,
    with the recordings of each of ``recording_sources`` (the calls or
    snapshots it was built from) left out under any key too, as
    ``withhold_call_recordings`` leaves them out. Changes ``row`` in place
    and returns it."""
    return withhold_call_recordings(
        row, [call_recording_source(source) for source in recording_sources]
    )


class RunTestListView(CallersCreditUnitMixin, APIView):
    """
    API View to list run tests for an organization with pagination and search
    """

    permission_classes = [IsAuthenticated]

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.gm = GeneralMethods()

    @_bounded_run_test_list_read
    @validated_request(
        query_serializer=RunTestFilterSerializer,
        responses={
            200: RunTestListPaginatedResponseSerializer,
            503: RunTestErrorResponseSerializer,
            500: RunTestErrorResponseSerializer,
        },
        reject_unknown_fields=True,
    )
    def get(self, request, *args, **kwargs):
        """
        Get paginated list of run tests for the user's organization
        Query Parameters:
        - search: search string to filter run tests by name
        - limit: number of items per page (default: 10)
        - page: page number (default: 1)
        - simulation_type: filter by source type (RunTest.SourceTypes values:
            'agent_definition' or 'prompt')
        - prompt_template_id: filter by prompt template ID (used when
            simulation_type is 'prompt')
        - agent_type: filter by agent type ('voice' or 'text'); 'text' also
            matches prompt simulations
        - summary: return the bounded list-card representation
        - environment_runs: when true, return only run tests owned by a hosted
            harness environment
        """
        try:
            # Get the organization of the logged-in user
            user_organization = request_organization(request)

            if not user_organization:
                return self.gm.not_found("Organization not found for the user.")

            query_data = request.validated_query_data
            summary = query_data.get("summary", False)
            run_tests = _filter_run_test_list(
                _readable_run_tests(request, user_organization),
                query_data,
            )
            default_workspace_id = _default_workspace_id(request, user_organization)
            run_tests = (
                _run_test_summary_queryset(
                    run_tests, default_workspace_id=default_workspace_id
                )
                if summary
                else _run_test_read_queryset(
                    run_tests, default_workspace_id=default_workspace_id
                )
            )

            # Annotate with the most recent execution's created_at
            run_tests = run_tests.annotate(last_run_at=Max("executions__created_at"))

            # Order by creation date (newest first)
            run_tests = run_tests.order_by("-created_at")

            # Apply pagination
            paginator = ExtendedPageNumberPagination()
            result_page = paginator.paginate_queryset(run_tests, request)

            # Serialize the data
            if summary:
                serializer = RunTestListSummarySerializer(result_page, many=True)
            else:
                serializer = RunTestSerializer(
                    result_page,
                    many=True,
                    context=harness_run_tests_context(result_page),
                )

            # Return paginated response
            return paginator.get_paginated_response(serializer.data)

        except (ReadDeadlineExceeded, DatabaseError):
            raise
        except Exception as e:
            return self.gm.internal_server_error_response(
                f"Failed to retrieve run tests: {str(e)}"
            )


class CreateRunTestView(CallersCreditUnitMixin, APIView):
    """
    API View to create a new RunTest
    """

    permission_classes = [IsAuthenticated]

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.gm = GeneralMethods()

    @viewer_denied("create a test run")
    @validated_request(
        request_serializer=CreateRunTestSerializer,
        responses={
            201: RunTestResponseSerializer,
            400: RunTestErrorResponseSerializer,
            404: RunTestErrorResponseSerializer,
            500: RunTestErrorResponseSerializer,
        },
        reject_unknown_fields=True,
        serializer_context=lambda request: {"request": request},
    )
    def post(self, request, *args, **kwargs):
        """Create a new RunTest"""
        try:
            validated_data = request.validated_data

            # Get the organization of the logged-in user
            user_organization = request_organization(request)

            if not user_organization:
                return self.gm.not_found("Organization not found for the user.")

            # Resolve the agent definition (and the version the new run test
            # will be pinned to, if one was requested) up-front so we can gate
            # on the pinned agent_type. Only voice simulations are
            # entitlement-gated; chat (text) simulations are available on
            # every plan.
            agent_definition = AgentDefinition.objects.get(
                id=validated_data["agent_definition_id"],
                organization=user_organization,
            )
            agent_version = validated_data.get("agent_version")
            if agent_version:
                # Pin only a version that belongs to the selected definition —
                # a same-org version from another agent would let a text agent's
                # snapshot answer the voice gate and hand the run a foreign
                # snapshot/credentials.
                try:
                    agent_version = AgentVersion.objects.get(
                        id=agent_version,
                        deleted=False,
                        organization=user_organization,
                        agent_definition=agent_definition,
                    )
                except AgentVersion.DoesNotExist:
                    return self.gm.not_found(
                        "Agent version not found for the selected agent definition."
                    )

            from simulate.services.hosted_runner import agent_field_for_version

            # No RunTest row exists yet, so read the exact version this call
            # will pin directly — no unsaved ORM instance needed.
            agent_type = agent_field_for_version(
                agent_definition,
                agent_version,
                "agent_type",
                agent_definition.agent_type,
            )
            if agent_type == AgentDefinition.AgentTypeChoices.VOICE:
                forbidden = _voice_sim_gate_response(user_organization, self.gm)
                if forbidden is not None:
                    return forbidden

            from model_hub.services.knowledge_base_scope import KnowledgeBaseUnavailable
            from model_hub.utils.eval_knowledge_base import (
                validate_eval_configs_knowledge_bases,
            )

            try:
                validate_eval_configs_knowledge_bases(
                    validated_data.get("evaluations_config", []),
                    organization=user_organization,
                    workspace=getattr(request, "workspace", None),
                )
            except KnowledgeBaseUnavailable as exc:
                return self.gm.bad_request(str(exc))

            # Evaluation groups come only from the request's organization and
            # current workspace, plus the sample groups. Any other id answers
            # 404 before anything is created.
            eval_groups = resolve_eval_groups(
                validated_data.get("evaluations_config", []),
                user_organization,
                getattr(request, "workspace", None),
            )
            if eval_groups is None:
                return self.gm.not_found("Evaluation group not found.")

            # Evaluation templates come only from those the caller can use:
            # the request's organization and current workspace, plus built-in
            # system templates. Any other id answers 404 before anything is
            # created.
            eval_templates = resolve_eval_templates(
                validated_data.get("evaluations_config", []),
                user_organization,
                getattr(request, "workspace", None),
            )
            if eval_templates is None:
                return self.gm.not_found("Evaluation template not found.")

            evaluations_config = validated_data.get("evaluations_config", [])
            try:
                runtime_configs = [
                    normalize_eval_runtime_config(
                        eval_templates[str(entry["template_id"])].config,
                        entry.get("config", {}),
                    )
                    if entry.get("template_id")
                    else None
                    for entry in evaluations_config
                ]
            except ValueError as exc:
                return self.gm.bad_request(str(exc))

            # Create the RunTest
            with transaction.atomic():
                # simulator_agent = SimulatorAgent.objects.get(
                #     id=validated_data['simulator_agent_id'],
                #     organization=user_organization
                # )

                run_test = RunTest.objects.create(
                    name=validated_data["name"],
                    description=validated_data.get("description", ""),
                    agent_definition=agent_definition,
                    agent_version=agent_version,
                    simulator_agent=None,
                    dataset_row_ids=validated_data.get("dataset_row_ids", []),
                    organization=user_organization,
                    enable_tool_evaluation=validated_data.get(
                        "enable_tool_evaluation", False
                    ),
                )

                # Add scenarios
                scenarios = Scenarios.objects.filter(
                    id__in=validated_data["scenario_ids"],
                    organization=user_organization,
                )
                run_test.scenarios.set(scenarios)

                # Handle evaluations - create SimulateEvalConfig instances
                eval_config_ids = validated_data.get("eval_config_ids", [])

                # Create SimulateEvalConfig instances from evaluations_config
                if evaluations_config:
                    for eval_config_data, runtime_config in zip(
                        evaluations_config, runtime_configs, strict=True
                    ):
                        # Get EvalTemplate by ID if template_id is provided (converted from templateId by middleware)
                        template_id = eval_config_data.get("template_id")
                        group_id = eval_config_data.get("eval_group")
                        eval_group = eval_groups[str(group_id)] if group_id else None

                        if template_id:
                            eval_template = eval_templates[str(template_id)]

                            # Create SimulateEvalConfig
                            SimulateEvalConfig.objects.create(
                                eval_template=eval_template,
                                name=eval_config_data.get(
                                    "name", f"Eval-{template_id}"
                                ),
                                config=runtime_config,
                                mapping=eval_config_data.get("mapping", {}),
                                run_test=run_test,
                                filters=eval_config_data.get("filters", []),
                                error_localizer=eval_config_data.get(
                                    "error_localizer", False
                                ),
                                model=eval_config_data.get("model", None),
                                eval_group=eval_group,
                                kb_id_id=eval_config_data.get("kb_id") or None,
                            )

                # Add existing evaluation configs if provided
                if eval_config_ids:
                    SimulateEvalConfig.objects.filter(
                        id__in=eval_config_ids, run_test__organization=user_organization
                    )

                replay_session_id = validated_data.get("replay_session_id")
                if replay_session_id:
                    replay_session = ReplaySession.objects.get(
                        id=replay_session_id,
                        project__organization=user_organization,
                    )
                    replay_session.current_step = ReplaySessionStep.COMPLETED
                    replay_session.run_test = run_test
                    replay_session.save(
                        update_fields=["current_step", "run_test", "updated_at"]
                    )

                # Serialize and return the created run test
                return Response(
                    _run_test_response_data(run_test), status=status.HTTP_201_CREATED
                )
        except ReplaySession.DoesNotExist:
            return self.gm.not_found(get_error_message("REPLAY_SESSION_NOT_FOUND"))

        except Exception as e:
            return self.gm.internal_server_error_response(
                f"Failed to create run test: {str(e)}"
            )


class RunTestDetailView(CallersCreditUnitMixin, APIView):
    """
    API View to retrieve, update, or delete a specific RunTest
    """

    permission_classes = [IsAuthenticated]

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.gm = GeneralMethods()

    @swagger_auto_schema(
        responses={
            200: RunTestResponseSerializer,
            404: RunTestErrorResponseSerializer,
            503: RunTestErrorResponseSerializer,
            500: RunTestErrorResponseSerializer,
        },
    )
    @_bounded_run_test_list_read
    def get(self, request, run_test_id, *args, **kwargs):
        """Retrieve a specific RunTest"""
        try:
            user_organization = request_organization(request)
            if not user_organization:
                return self.gm.not_found("Organization not found for the user.")
            run_test = get_object_or_404(
                _run_test_read_queryset(
                    _readable_run_tests(request, user_organization),
                    default_workspace_id=_default_workspace_id(
                        request, user_organization
                    ),
                ),
                id=run_test_id,
            )

            serializer = RunTestSerializer(run_test)
            return Response(serializer.data, status=status.HTTP_200_OK)

        except (Http404, RunTest.DoesNotExist):
            return self.gm.not_found("Run test not found")
        except Exception as e:
            return self.gm.internal_server_error_response(
                f"Failed to retrieve run test: {str(e)}"
            )

    @validated_request(
        request_serializer=UpdateRunTestSerializer,
        responses={
            200: RunTestResponseSerializer,
            400: RunTestErrorResponseSerializer,
            404: RunTestErrorResponseSerializer,
            409: RunTestErrorResponseSerializer,
            500: RunTestErrorResponseSerializer,
        },
        reject_unknown_fields=True,
        partial_request_validation=True,
    )
    def patch(self, request, run_test_id, *args, **kwargs):
        """Update a specific RunTest"""
        try:
            user_organization = request_organization(request)
            if not user_organization:
                return self.gm.not_found("Organization not found for the user.")
            run_test = get_object_or_404(
                RunTest,
                run_test_workspace_filter(request),
                id=run_test_id,
                organization=user_organization,
                deleted=False,
            )

            validated_data = request.validated_data

            # Update fields if provided
            with transaction.atomic():
                if "name" in validated_data:
                    run_test.name = validated_data["name"]

                if "description" in validated_data:
                    run_test.description = validated_data["description"]

                if "agent_definition_id" in validated_data:
                    agent_definition = AgentDefinition.objects.get(
                        id=validated_data["agent_definition_id"],
                        organization=user_organization,
                    )
                    run_test.agent_definition = agent_definition

                if "simulator_agent_id" in validated_data:
                    simulator_agent = SimulatorAgent.objects.get(
                        run_test_simulator_agent_scope(run_test),
                        id=validated_data["simulator_agent_id"],
                        organization=user_organization,
                    )
                    run_test.simulator_agent = simulator_agent

                if "dataset_row_ids" in validated_data:
                    run_test.dataset_row_ids = validated_data["dataset_row_ids"]

                if "eval_config_ids" in validated_data:
                    eval_configs = list(
                        SimulateEvalConfig.objects.filter(
                            run_test_workspace_filter(request, "run_test"),
                            id__in=validated_data["eval_config_ids"],
                            run_test__organization=user_organization,
                        )
                    )
                    for eval_config in eval_configs:
                        if eval_config.run_test_id != run_test.id:
                            refusal = harness_column_refusal(eval_config)
                            if refusal is not None:
                                return self.gm.custom_error_response(
                                    status.HTTP_409_CONFLICT,
                                    refusal,
                                    code=HARNESS_RESULT_COLUMN,
                                )
                    # Update the run_test field for existing eval configs
                    for eval_config in eval_configs:
                        eval_config.run_test = run_test
                        eval_config.save()

                if "scenario_ids" in validated_data:
                    scenarios = Scenarios.objects.filter(
                        id__in=validated_data["scenario_ids"],
                        organization=user_organization,
                    )
                    run_test.scenarios.set(scenarios)

                run_test.save()

                # Serialize and return the updated run test
                return Response(
                    _run_test_response_data(run_test), status=status.HTTP_200_OK
                )

        except (Http404, RunTest.DoesNotExist):
            return self.gm.not_found("Run test not found")
        except Exception as e:
            return self.gm.internal_server_error_response(
                f"Failed to update run test: {str(e)}"
            )

    @swagger_auto_schema(
        responses={
            200: RunTestMessageResponseSerializer,
            404: RunTestErrorResponseSerializer,
            500: RunTestErrorResponseSerializer,
        },
    )
    def delete(self, request, run_test_id, *args, **kwargs):
        """Delete a specific RunTest (soft delete)"""
        try:
            user_organization = request_organization(request)
            if not user_organization:
                return self.gm.not_found("Organization not found for the user.")
            run_test = get_object_or_404(
                RunTest,
                run_test_workspace_filter(request),
                id=run_test_id,
                organization=user_organization,
                deleted=False,
            )

            refusal = _environment_owned_refusal(self.gm, run_test)
            if refusal is not None:
                return refusal

            # Soft delete the run test
            _soft_delete_run_test_eval_configs(run_test)
            run_test.delete()  # This calls the custom delete method that sets deleted=True

            response_serializer = RunTestMessageResponseSerializer(
                {"message": "Run test deleted successfully"}
            )
            return Response(response_serializer.data, status=status.HTTP_200_OK)

        except (Http404, RunTest.DoesNotExist):
            return self.gm.not_found("Run test not found")
        except Exception as e:
            return self.gm.internal_server_error_response(
                f"Failed to delete run test: {str(e)}"
            )


class RunTestExecutionView(CallersCreditUnitMixin, APIView):
    """
    API View to execute a test run with all its scenarios
    """

    permission_classes = [IsAuthenticated]

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.gm = GeneralMethods()

    @viewer_denied("start a paid run")
    @validated_request(
        request_serializer=ExecuteRunTestSerializer,
        responses={
            200: RunTestExecutionResponseSerializer,
            400: RunTestErrorResponseSerializer,
            402: RunTestErrorResponseSerializer,
            404: RunTestErrorResponseSerializer,
            422: RunLimitRefusalSerializer,
            500: RunTestErrorResponseSerializer,
        },
        reject_unknown_fields=True,
        serializer_context=credit_unit_context,
    )
    def post(self, request, run_test_id, *args, **kwargs):
        """Execute a test run"""
        try:
            # Get the organization of the logged-in user
            user_organization = request_organization(request)

            if not user_organization:
                return self.gm.not_found("Organization not found for the user.")

            # Get the run test
            run_test = get_object_or_404(
                RunTest,
                run_test_workspace_filter(request),
                id=run_test_id,
                organization=user_organization,
                deleted=False,
            )

            is_voice_agent = False
            if run_test.agent_definition:
                from simulate.services.hosted_runner import agent_field_for_run

                # Read the pinned version's agent_type, not the column, so
                # this gate cannot disagree with what the eligibility check
                # and the builder resolve for the same run.
                agent_type = agent_field_for_run(
                    run_test, "agent_type", run_test.agent_definition.agent_type
                )
                is_voice_agent = agent_type == AgentDefinition.AgentTypeChoices.VOICE
                if is_voice_agent:
                    forbidden = _voice_sim_gate_response(user_organization, self.gm)
                    if forbidden is not None:
                        return forbidden

            # Get parameters from the runtime-validated request contract.
            scenario_ids = request.validated_data.get("scenario_ids", [])
            simulator_id = request.validated_data.get("simulator_id", None)
            requested_max_credits = request.validated_data.get("max_credits")
            # select_all = request.data.get("select_all", False)

            # Get all available scenario IDs for this run test, inside the
            # organization and workspace scope its runs load scenarios from
            run_test_scenario_ids = list(
                run_test.scenarios.filter(
                    run_test_scenario_scope(run_test), deleted=False
                ).values_list("id", flat=True)
            )

            if scenario_ids:
                # A run executes only scenarios attached to this run test.
                attached_ids = {
                    str(scenario_id) for scenario_id in run_test_scenario_ids
                }
                requested_ids = {str(scenario_id) for scenario_id in scenario_ids}
                if not requested_ids <= attached_ids:
                    return self.gm.not_found(
                        "One or more selected scenarios are not attached to this run test."
                    )
                final_scenario_ids = scenario_ids
            else:
                final_scenario_ids = [
                    str(scenario_id) for scenario_id in run_test_scenario_ids
                ]

            # Validate that at least one scenario is available for execution
            if not final_scenario_ids:
                return self.gm.bad_request(
                    "At least one scenario is required to execute the test."
                )

            gate_response = check_scenarios_incomplete(final_scenario_ids, run_test)
            if gate_response is not None:
                return gate_response

            # A repository-backed ALK run owns its complete environment lifecycle. Running it
            # again from the simulation header must therefore return to the saved harness job;
            # the generic hosted runner can execute calls, but cannot recreate/reset that job's
            # Compose/process environment or seeded world.
            repository_execution = _latest_repository_harness_execution(run_test)
            refusal = call_usage_response(
                run_test,
                repository_execution,
                job_id=_repository_harness_job_id(repository_execution)
                if repository_execution
                else None,
            )
            if refusal is not None:
                return refusal
            if repository_execution is not None:
                if requested_max_credits is not None:
                    from simulate.services.hosted_harness import HostedHarnessError

                    return Response(
                        HostedHarnessError(
                            "run_limit_unavailable",
                            "Run credit limits must be set on the environment run endpoint for repository harness runs.",
                            status_code=422,
                        ).as_dict(),
                        status=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    )
                if set(map(str, final_scenario_ids)) != set(
                    map(str, repository_execution.scenario_ids or [])
                ):
                    return self.gm.bad_request(
                        "Repository harness reruns currently require the complete saved scenario "
                        "suite so the recreated environment and seeded worlds remain aligned."
                    )
                from simulate.services.hosted_harness import HostedHarnessError

                try:
                    queued = _dispatch_repository_harness_rerun(
                        repository_execution, environment_values={}
                    )
                except HostedHarnessError as exc:
                    if exc.code not in _CREDENTIALS_RERUN_REFUSALS:
                        raise
                    return Response(exc.as_dict(), status=exc.status_code)
                return Response(
                    {
                        "message": (
                            "Saved harness environment restart and full simulation rerun queued"
                        ),
                        "execution_id": _queued_execution_id(
                            queued, repository_execution.id
                        ),
                        "run_test_id": str(run_test.id),
                        "status": queued.get("status", {}).get("stage", "queued"),
                        "total_scenarios": len(final_scenario_ids),
                        "total_calls": 0,
                        "scenario_ids": [str(value) for value in final_scenario_ids],
                    },
                    status=status.HTTP_200_OK,
                )

            from simulate.services.harness_usage import resolve_run_limit
            from simulate.services.hosted_harness import HostedHarnessError

            use_hosted_runner = getattr(
                app_settings, "HOSTED_RUNNER_ENABLED", False
            ) and self._hosted_runner_eligible(run_test)
            # Only the native voice paths (CallExecutionWorkflow / legacy TestExecutor)
            # enforce per-run credit limits per call. SimulationRunnerWorkflow and
            # non-voice native paths have no per-call credit gate, so never promise a cap.
            enforces_run_limit = is_voice_agent and not use_hosted_runner
            if enforces_run_limit:
                try:
                    resolved_max_credits = resolve_run_limit(
                        run_test.workspace_id,
                        requested_max_credits,
                        apply_policy=True,
                        voice=True,
                    )
                except HostedHarnessError as exc:
                    return Response(exc.as_dict(), status=exc.status_code)
            else:
                if requested_max_credits is not None:
                    return Response(
                        HostedHarnessError(
                            "run_limit_unavailable",
                            "This voice simulation cannot have a credit limit."
                            if is_voice_agent
                            else "Text simulations cannot have a credit limit. "
                            "Limits hold for environment runs and voice simulations.",
                            status_code=422,
                        ).as_dict(),
                        status=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    )
                resolved_max_credits = None

            # A requested simulator agent must be in the run test's organization
            # and workspace scope; any other id answers as a missing agent.
            if (
                simulator_id
                and not SimulatorAgent.objects.filter(
                    run_test_simulator_agent_scope(run_test), id=simulator_id
                ).exists()
            ):
                return self.gm.not_found("Simulator agent not found")

            # Route to the hosted runner (released SDK) when enabled and the run
            # is eligible; otherwise dispatch to the Temporal workflow engine.
            if use_hosted_runner:
                result = self._execute_with_hosted_runner(
                    run_test=run_test,
                    scenario_ids=final_scenario_ids,
                    simulator_id=simulator_id,
                )
            else:
                result = self._execute_with_temporal(
                    run_test=run_test,
                    scenario_ids=final_scenario_ids,
                    simulator_id=simulator_id,
                    max_credits=resolved_max_credits,
                    track_run_budget=enforces_run_limit,
                )

            if result["success"]:
                return Response(
                    {
                        "message": "Test execution started successfully",
                        "execution_id": result["execution_id"],
                        "run_test_id": result["run_test_id"],
                        "status": result["status"],
                        "total_scenarios": result["total_scenarios"],
                        "total_calls": result.get("total_calls", 0),
                        "skipped_dataset_row_count": result.get(
                            "skipped_dataset_row_count", 0
                        ),
                        "scenario_ids": [
                            str(scenario_id) for scenario_id in final_scenario_ids
                        ],
                        "max_credits": resolved_max_credits,
                    },
                    status=status.HTTP_200_OK,
                )
            else:
                return self.gm.bad_request(result["error"])

        except Http404:
            return self.gm.not_found("Run test not found")
        except Exception as e:
            return self.gm.internal_server_error_response(
                f"Failed to execute test: {str(e)}"
            )

    def _execute_with_temporal(
        self,
        run_test: RunTest,
        scenario_ids: list[str],
        simulator_id: str | None,
        max_credits: Decimal | int | None = None,
        track_run_budget: bool = False,
    ) -> dict:
        """
        Execute test using Temporal workflow.

        Creates TestExecution record and starts TestExecutionWorkflow.
        The workflow handles all orchestration (setup, call creation, execution).
        It runs every live row of each scenario's dataset, so the run test's saved
        row selection (``dataset_row_ids``) neither stops the run nor skips a row.
        """
        from simulate.services.alk_simulate_ingestion import (
            NATIVE_TEMPORAL_RESULT_SINK,
            with_result_sink,
        )
        from simulate.services.harness_usage import (
            NATIVE_RUN_BUDGET_KEY,
            is_cloud_billing_active,
        )
        from simulate.services.stranded_runs_sweep import (
            REASON_TEST_EXEC_NOT_SCHEDULED,
        )
        from simulate.temporal.client import start_test_execution_workflow

        test_execution = None
        try:
            # Get simulator agent if provided
            simulator_agent = None
            if simulator_id:
                try:
                    simulator_agent = SimulatorAgent.objects.get(
                        run_test_simulator_agent_scope(run_test), id=simulator_id
                    )
                except SimulatorAgent.DoesNotExist:
                    # An id outside the run test's scope is not forwarded;
                    # the run test's own agent is used.
                    simulator_id = None
                    simulator_agent = run_test.simulator_agent
            else:
                simulator_agent = run_test.simulator_agent

            exec_metadata: dict = with_result_sink(
                {GRADING_SNAPSHOT_KEY: build_grading_snapshot(run_test)},
                NATIVE_TEMPORAL_RESULT_SINK,
            )
            if track_run_budget and (
                max_credits is not None or is_cloud_billing_active()
            ):
                from simulate.services.harness_usage import json_credit_value

                exec_metadata[NATIVE_RUN_BUDGET_KEY] = {
                    "max_credits": json_credit_value(max_credits),
                    "eval_cost_usd": "0.0000",
                    "unit": "usd_1",
                }
            # Create TestExecution record
            test_execution = TestExecution.objects.create(
                run_test=run_test,
                status=TestExecution.ExecutionStatus.PENDING,
                started_at=timezone.now(),
                total_scenarios=len(scenario_ids),
                scenario_ids=[str(sid) for sid in scenario_ids],
                picked_up_by_executor=False,
                simulator_agent=simulator_agent,
                agent_definition=run_test.agent_definition,
                agent_version=run_test.agent_version,
                execution_metadata=exec_metadata,
            )

            # Start Temporal workflow
            workflow_id = start_test_execution_workflow(
                test_execution_id=str(test_execution.id),
                run_test_id=str(run_test.id),
                org_id=str(run_test.organization_id),
                scenario_ids=scenario_ids,
                simulator_id=str(simulator_id) if simulator_id else None,
            )

            logger.info(
                f"Started Temporal workflow {workflow_id} for test execution {test_execution.id}"
            )

            return {
                "success": True,
                "run_test_id": str(run_test.id),
                "execution_id": str(test_execution.id),
                "workflow_id": workflow_id,
                "status": "started",
                "total_scenarios": len(scenario_ids),
                "total_calls": 0,  # Will be set by workflow after setup
            }

        except Exception as e:
            logger.exception(f"Failed to start Temporal workflow: {str(e)}")
            if test_execution is not None:
                now = timezone.now()
                TestExecution.objects.filter(
                    id=test_execution.id,
                    status=TestExecution.ExecutionStatus.PENDING,
                ).update(
                    status=TestExecution.ExecutionStatus.FAILED,
                    picked_up_by_executor=False,
                    error_reason=REASON_TEST_EXEC_NOT_SCHEDULED,
                    completed_at=now,
                    updated_at=now,
                )
            return {
                "success": False,
                "error": f"Failed to start test execution: {str(e)}",
                "run_test_id": str(run_test.id),
            }

    def _hosted_runner_eligible(self, run_test: RunTest) -> bool:
        """Chat (TEXT) always routes to the hosted runner. Voice routes only
        when HOSTED_RUNNER_VOICE_ENABLED is on (default off ⇒ voice stays on
        the native path, no regression).

        ``agent_type`` is read via ``agent_field_for_run`` (pinned version's
        snapshot first, same as the builder) rather than the bare
        ``AgentDefinition.agent_type`` column, so this gate cannot disagree
        with what ``build_start_runner_job`` resolves for the same run.
        This call has no ``TestExecution`` yet (dispatched before one is
        created), so it can only resolve ``run_test.agent_version`` /
        ``latest_version`` — the fresh-run case, where the created execution's
        pin always matches the RunTest's."""
        agent_definition = run_test.agent_definition
        if agent_definition is None:
            return False
        from simulate.services.hosted_runner import agent_field_for_run

        agent_type = agent_field_for_run(
            run_test, "agent_type", agent_definition.agent_type
        )
        if agent_type == AgentDefinition.AgentTypeChoices.TEXT:
            return True
        return _hosted_execution_eligible(run_test)

    def _hosted_runner_mode(self, run_test: RunTest, test_execution=None) -> str:
        from simulate.services.hosted_runner import (
            resolve_run_agent_version,
            resolve_runner_mode,
        )

        agent_version = resolve_run_agent_version(run_test, test_execution)
        return resolve_runner_mode(run_test.agent_definition, agent_version)

    def _execute_with_hosted_runner(
        self,
        run_test: RunTest,
        scenario_ids: list[str],
        simulator_id: str | None,
    ) -> dict:
        """Dispatch the run to the hosted simulation-runner (released SDK).

        Pre-creates the TestExecution (so the UI has an id immediately) and
        starts SimulationRunnerWorkflow; results stream back via ALK ingestion.
        """
        from simulate.services.alk_simulate_ingestion import (
            HOSTED_RUNNER_RESULT_SINK,
            precreate_alk_sim_call_executions,
            with_result_sink,
        )
        from simulate.services.stranded_runs_sweep import (
            REASON_TEST_EXEC_NOT_SCHEDULED,
        )
        from simulate.temporal.client import start_simulation_runner_workflow

        test_execution = None
        try:
            simulator_agent = None
            if simulator_id:
                try:
                    simulator_agent = SimulatorAgent.objects.get(
                        run_test_simulator_agent_scope(run_test), id=simulator_id
                    )
                except SimulatorAgent.DoesNotExist:
                    # An id outside the run test's scope is not forwarded;
                    # the run test's own agent is used.
                    simulator_id = None
                    simulator_agent = run_test.simulator_agent
            else:
                simulator_agent = run_test.simulator_agent

            # The hosted runner records this execution's call results.
            exec_metadata: dict = with_result_sink(
                {GRADING_SNAPSHOT_KEY: build_grading_snapshot(run_test)},
                HOSTED_RUNNER_RESULT_SINK,
            )
            test_execution = TestExecution.objects.create(
                run_test=run_test,
                status=TestExecution.ExecutionStatus.PENDING,
                started_at=timezone.now(),
                total_scenarios=len(scenario_ids),
                scenario_ids=[str(sid) for sid in scenario_ids],
                picked_up_by_executor=True,
                simulator_agent=simulator_agent,
                agent_definition=run_test.agent_definition,
                agent_version=run_test.agent_version,
                execution_metadata=exec_metadata,
            )
            call_execution_ids = precreate_alk_sim_call_executions(test_execution)

            workflow_id = start_simulation_runner_workflow(
                test_execution_id=str(test_execution.id),
                run_test_id=str(run_test.id),
                org_id=str(run_test.organization_id),
                scenario_ids=[str(sid) for sid in scenario_ids],
                mode=self._hosted_runner_mode(run_test, test_execution),
                simulator_id=str(simulator_id) if simulator_id else None,
            )

            logger.info(
                f"Started hosted SimulationRunnerWorkflow {workflow_id} "
                f"for test execution {test_execution.id}"
            )

            return {
                "success": True,
                "run_test_id": str(run_test.id),
                "execution_id": str(test_execution.id),
                "workflow_id": workflow_id,
                "status": "started",
                "total_scenarios": len(scenario_ids),
                "total_calls": len(call_execution_ids),
            }
        except Exception as e:
            logger.exception(f"Failed to start hosted runner workflow: {str(e)}")
            if test_execution is not None:
                now = timezone.now()
                TestExecution.objects.filter(
                    id=test_execution.id,
                    status=TestExecution.ExecutionStatus.PENDING,
                ).update(
                    status=TestExecution.ExecutionStatus.FAILED,
                    picked_up_by_executor=False,
                    error_reason=REASON_TEST_EXEC_NOT_SCHEDULED,
                    completed_at=now,
                    updated_at=now,
                )
            return {
                "success": False,
                "error": f"Failed to start hosted test execution: {str(e)}",
                "run_test_id": str(run_test.id),
            }


class TestExecutionStatusView(APIView):
    """
    API View to get test execution status
    """

    permission_classes = [IsAuthenticated]

    @swagger_auto_schema(
        responses={
            200: TestExecutionStatusSerializer,
            404: ErrorResponseSerializer,
            500: ErrorResponseSerializer,
        },
    )
    def get(self, request, run_test_id, *args, **kwargs):
        """Get test execution status"""
        try:
            # Get the organization of the logged-in user
            user_organization = request_organization(request)

            if not user_organization:
                return _gm.not_found("Organization not found for the user.")

            # Get the run test
            get_object_or_404(
                _readable_run_tests(request, user_organization),
                id=run_test_id,
            )
            test_executor = TestExecutor(initialize_voice_service=False)

            # Get test execution status
            result = test_executor.get_test_status(run_test_id)

            return Response(result, status=status.HTTP_200_OK)

        except Http404:
            return _gm.not_found("Run test not found")
        except Exception as e:
            return _gm.internal_server_error_response(
                f"Failed to get test status: {str(e)}"
            )


# A run in one of these has finished; stopping it leaves its outcome as it is.
FINISHED_RUN_STATUSES = (
    TestExecution.ExecutionStatus.COMPLETED,
    TestExecution.ExecutionStatus.FAILED,
    TestExecution.ExecutionStatus.CANCELLED,
)


def _is_temporal_workflow_not_found(exc: BaseException) -> bool:
    """Return True when Temporal reports the target workflow already ended."""
    try:
        from temporalio.service import RPCError, RPCStatusCode
    except ImportError:
        return False
    return isinstance(exc, RPCError) and exc.status == RPCStatusCode.NOT_FOUND


class TestExecutionCancelView(APIView):
    """
    API View to cancel a test execution
    Supports cancelling by run_test_id (latest execution) or specific test_execution_id
    """

    permission_classes = [IsAuthenticated]

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.gm = GeneralMethods()

    @viewer_denied("cancel a run")
    @validated_request(
        request_serializer=EmptyRequestSerializer,
        responses={
            200: CancelTestExecutionResponseSerializer,
            400: ErrorResponseSerializer,
            404: ErrorResponseSerializer,
            409: ErrorResponseSerializer,
            500: ErrorResponseSerializer,
        },
        reject_unknown_fields=True,
    )
    def post(self, request, run_test_id=None, test_execution_id=None, *args, **kwargs):
        """Cancel a test execution"""
        try:
            # Get the organization of the logged-in user
            user_organization = request_organization(request)

            if not user_organization:
                return self.gm.not_found("Organization not found for the user.")

            # Verify access to the test
            if test_execution_id:
                # Verify user has access to this test execution
                test_execution = get_object_or_404(
                    user_executions(),
                    run_test_workspace_filter(request, "run_test"),
                    id=test_execution_id,
                    run_test__organization=user_organization,
                    run_test__deleted=False,
                )
            elif run_test_id:
                # Verify user has access to this run test
                run_test = get_object_or_404(
                    RunTest,
                    run_test_workspace_filter(request),
                    id=run_test_id,
                    organization=user_organization,
                    deleted=False,
                )
                latest_execution = (
                    user_executions()
                    .filter(run_test=run_test)
                    .order_by("-created_at")
                    .first()
                )
                if latest_execution is None:
                    return self.gm.not_found("Test execution not found")
                test_execution = latest_execution
            else:
                return self.gm.bad_request(
                    "Either run_test_id or test_execution_id must be provided"
                )

            if is_regrading_a_finished_harness_run(test_execution):
                return self.gm.custom_error_response(
                    status.HTTP_409_CONFLICT,
                    "Grading can't be stopped. It finishes on its own.",
                )

            # A finished run keeps its outcome: stopping it would turn Completed or
            # Failed into Cancelled. One conditional UPDATE, so a run that finishes
            # at the same moment is not overwritten either.
            stopping = (
                TestExecution.no_workspace_objects.filter(id=test_execution.id)
                .exclude(status__in=FINISHED_RUN_STATUSES)
                .update(
                    status=TestExecution.ExecutionStatus.CANCELLING,
                    updated_at=timezone.now(),
                )
            )
            if not stopping:
                return self.gm.custom_error_response(
                    status.HTTP_409_CONFLICT, "This run has already finished."
                )
            test_execution.status = TestExecution.ExecutionStatus.CANCELLING
            from simulate.utils.websocket_notifications import (
                schedule_test_execution_update,
            )

            schedule_test_execution_update(
                test_execution.id,
                state=TestExecution.ExecutionStatus.CANCELLING,
            )

            result = self._cancel_with_temporal(test_execution)

            if result["success"]:
                response_data = {
                    "success": True,
                    "message": result.get(
                        "message", "Test execution cancellation initiated"
                    ),
                    "test_execution_id": result.get("test_execution_id"),
                }
                return Response(
                    CancelTestExecutionResponseSerializer(response_data).data,
                    status=status.HTTP_200_OK,
                )
            else:
                return self.gm.bad_request(result.get("error", "Failed to cancel test"))

        except Http404:
            return self.gm.not_found("Test execution not found")
        except Exception as e:
            traceback.print_exc()
            return self.gm.internal_server_error_response(
                f"Failed to cancel test: {str(e)}"
            )

    def _cancel_hosted_harness_job(self, test_execution, hosted_job) -> dict:
        """Record cancellation for a hosted harness job and signal its runner."""
        from simulate.models import HostedHarnessJob
        from simulate.services.hosted_harness import request_cancellation
        from simulate.temporal.client import cancel_hosted_harness_gateway_workflow

        reason = "user_canceled"
        test_execution_id = str(test_execution.id)
        was_waiting = hosted_job.state == HostedHarnessJob.State.WAITING_FOR_CAPACITY
        canceled_job = request_cancellation(hosted_job, reason)
        if canceled_job.state == HostedHarnessJob.State.CANCELED:
            if (
                was_waiting
                or canceled_job.cancel_confirmed_by
                == HostedHarnessJob.CancelConfirmation.SANDBOX_ABSENT
            ):
                try:
                    cancel_hosted_harness_gateway_workflow(str(hosted_job.id))
                except Exception:
                    logger.warning(
                        "hosted simulation waiting workflow cancel signal failed job=%s",
                        hosted_job.id,
                        exc_info=True,
                    )
            return {
                "success": True,
                "message": "Hosted simulation cancelled",
                "test_execution_id": test_execution_id,
            }
        signal_sent = True
        try:
            cancel_hosted_harness_gateway_workflow(str(hosted_job.id))
        except Exception as exc:
            signal_sent = False
            if _is_temporal_workflow_not_found(exc):
                logger.info(
                    "hosted simulation workflow already ended before cancel signal job=%s",
                    hosted_job.id,
                )
            else:
                logger.warning(
                    "hosted simulation workflow cancellation signal failed job=%s: %s",
                    hosted_job.id,
                    exc,
                )
            from simulate.services.live_view_flag import live_view_enabled
            from simulate.tasks.hosted_harness_cancel import (
                schedule_deferred_harness_cancel,
            )

            # With live view on, cleanup is retried by a deferred workflow; otherwise
            # (or when it cannot be scheduled) it runs here.
            if not live_view_enabled(
                org=getattr(hosted_job, "organization_id", None)
            ) or not schedule_deferred_harness_cancel(
                str(hosted_job.id), reason=reason
            ):
                from simulate.services.hosted_harness_gateway import (
                    HostedHarnessGateway,
                )

                HostedHarnessGateway(require_provider=False).cancel(
                    hosted_job, reason=reason
                )
                signal_sent = True
        return {
            "success": True,
            "message": (
                "Cancellation signal sent to hosted simulation"
                if signal_sent
                else "Cancellation recorded; cleanup deferred"
            ),
            "test_execution_id": test_execution_id,
        }

    def _cancel_with_temporal(self, test_execution) -> dict:
        """Cancel test execution via Temporal workflow, with DB fallback.

        Tries the native TestExecutionWorkflow, hosted
        SimulationRunnerWorkflow, and any active RerunCoordinatorWorkflow.
        """
        from simulate.models import HostedHarnessJob
        from simulate.temporal.client import (
            cancel_simulation_runner_workflow,
            cancel_test_execution,
            cancel_workflow,
        )

        test_execution_id = str(test_execution.id)

        hosted_job = HostedHarnessJob.no_workspace_objects.filter(
            test_execution_id=test_execution.id
        ).first()
        if hosted_job is not None:
            return self._cancel_hosted_harness_job(test_execution, hosted_job)

        any_cancelled = False

        try:
            # Try cancelling the original TestExecutionWorkflow (fresh run)
            if cancel_test_execution(test_execution_id):
                any_cancelled = True

            # Hosted SDK runs use SimulationRunnerWorkflow rather than the
            # native TestExecutionWorkflow. Cancel both IDs because the view
            # is shared by both execution paths.
            if cancel_simulation_runner_workflow(test_execution_id):
                any_cancelled = True

            # Try cancelling the active RerunCoordinatorWorkflow (rerun)
            active_rerun_wf_id = None
            if test_execution.execution_metadata:
                active_rerun_wf_id = test_execution.execution_metadata.get(
                    "active_rerun_workflow_id"
                )

            if active_rerun_wf_id and cancel_workflow(
                active_rerun_wf_id, cancel_signal="cancel"
            ):
                any_cancelled = True

            if any_cancelled:
                return {
                    "success": True,
                    "message": "Cancellation signal sent to workflow",
                    "test_execution_id": test_execution_id,
                }
            else:
                logger.warning(
                    f"No Temporal workflows found for {test_execution_id}, "
                    f"falling back to DB cancellation"
                )
                return self._cancel_via_db(test_execution_id)

        except Exception as e:
            logger.exception(f"Failed to cancel Temporal workflow: {str(e)}")
            return self._cancel_via_db(test_execution_id)

    def _cancel_via_db(self, test_execution_id: str) -> dict:
        """Fallback: cancel test execution directly in DB when Temporal is unavailable."""
        try:
            needs_voice_service = (
                CallExecution.objects.filter(test_execution_id=test_execution_id)
                .exclude(service_provider_call_id__isnull=True)
                .exclude(service_provider_call_id="")
                .exists()
            )
            test_executor = TestExecutor(initialize_voice_service=needs_voice_service)
            return test_executor.cancel_test(test_execution_id=test_execution_id)
        except Exception as e:
            logger.exception(f"DB fallback cancellation also failed: {str(e)}")
            return {
                "success": False,
                "error": f"Failed to cancel test execution: {str(e)}",
                "test_execution_id": test_execution_id,
            }


class AllActiveTestsView(APIView):
    """
    API View to get all active tests
    """

    permission_classes = [IsAuthenticated]

    @swagger_auto_schema(
        responses={
            200: AllActiveTestsSerializer,
            404: ErrorResponseSerializer,
            500: ErrorResponseSerializer,
        },
    )
    def get(self, request, *args, **kwargs):
        """Get all active tests"""
        try:
            # Get the organization of the logged-in user
            user_organization = request_organization(request)

            if not user_organization:
                return _gm.not_found("Organization not found for the user.")
            test_executor = TestExecutor(initialize_voice_service=False)

            # Get all active tests
            active_tests = test_executor.get_all_active_tests()

            return Response(
                {"active_tests": active_tests, "total_active": len(active_tests)},
                status=status.HTTP_200_OK,
            )

        except Exception as e:
            return _gm.internal_server_error_response(
                f"Failed to get active tests: {str(e)}"
            )


class RunTestAPIView(CallersCreditUnitMixin, APIView):
    """
    API View to list run tests for an organization with pagination and search
    """

    permission_classes = [IsAuthenticated]

    @_bounded_run_test_list_read
    @validated_request(
        query_serializer=RunTestFilterSerializer,
        responses={
            200: RunTestResponseSerializer(many=True),
            404: RunTestErrorResponseSerializer,
            503: RunTestErrorResponseSerializer,
            500: RunTestErrorResponseSerializer,
        },
        reject_unknown_fields=True,
    )
    def get(self, request, *args, **kwargs):
        """
        Get paginated list of run tests for the user's organization
        Query Parameters:
        - search: search string to filter run tests by name
        - limit: number of items per page (default: 10)
        - page: page number (default: 1)
        - simulation_type: filter by source type (RunTest.SourceTypes values:
            'agent_definition' or 'prompt')
        - prompt_template_id: filter by prompt template ID (used when
            simulation_type is 'prompt')
        - agent_type: filter by agent type ('voice' or 'text'); 'text' also
            matches prompt simulations
        - summary: return the bounded list-card representation
        - environment_runs: when true, return only run tests owned by a hosted
            harness environment
        """
        try:
            # Get the organization of the logged-in user
            user_organization = request_organization(request)

            if not user_organization:
                return _gm.not_found("Organization not found for the user.")

            query_data = request.validated_query_data
            summary = query_data.get("summary", False)
            run_tests = _filter_run_test_list(
                _readable_run_tests(request, user_organization),
                query_data,
            )
            default_workspace_id = _default_workspace_id(request, user_organization)
            run_tests = (
                _run_test_summary_queryset(
                    run_tests, default_workspace_id=default_workspace_id
                )
                if summary
                else _run_test_read_queryset(
                    run_tests, default_workspace_id=default_workspace_id
                )
            )

            if summary:
                run_tests = run_tests.annotate(
                    last_run_at=Max("executions__created_at")
                )

            # Order by creation date (newest first)
            run_tests = run_tests.order_by("-created_at")

            # Apply pagination
            paginator = ExtendedPageNumberPagination()
            result_page = paginator.paginate_queryset(run_tests, request)

            # Serialize the data
            if summary:
                serializer = RunTestListSummarySerializer(result_page, many=True)
            else:
                serializer = RunTestSerializer(
                    result_page,
                    many=True,
                    context=harness_run_tests_context(result_page),
                )

            # Return paginated response
            return paginator.get_paginated_response(serializer.data)

        except NotFound:
            raise
        except (ReadDeadlineExceeded, DatabaseError):
            raise
        except Exception as e:
            return _gm.internal_server_error_response(
                f"Failed to retrieve run tests: {str(e)}"
            )


class TestExecutionAPIView(APIView):
    """
    API View to list test executions for an organization with pagination and search
    """

    permission_classes = [IsAuthenticated]

    @validated_request(
        query_serializer=TestExecutionListQuerySerializer,
        responses={
            200: TestExecutionSerializer(many=True),
            404: RunTestErrorResponseSerializer,
            500: RunTestErrorResponseSerializer,
        },
    )
    def get(self, request, *args, **kwargs):
        """
        Get paginated list of test executions for the user's organization
        Query Parameters:
        - search: search string to filter test executions by run test name
        - status: filter by execution status
        - limit: number of items per page (default: 10)
        - page: page number (default: 1)
        """
        try:
            # Get the organization of the logged-in user
            user_organization = request_organization(request)

            if not user_organization:
                return _gm.not_found("Organization not found for the user.")

            # Get query parameters
            search_query = request.validated_query_data["search"]
            status_filter = request.validated_query_data["status"]

            # Filter test executions by organization and workspace. Call metrics
            # are counted for the listed page only, and nested calls are bounded
            # per execution (no unbounded transcript prefetch).
            test_executions = (
                user_executions()
                .filter(
                    run_test_workspace_filter(request, "run_test"),
                    run_test__organization=user_organization,
                    run_test__deleted=False,
                )
                .select_related(
                    "run_test",
                    "run_test__agent_definition",
                    "simulator_agent",
                    "agent_definition",
                )
            )

            # Apply search filter if search query is provided
            if search_query:
                pattern = rf"(?i){re.escape(search_query)}"
                test_executions = test_executions.filter(
                    models.Q(run_test__name__regex=pattern)
                    | models.Q(run_test__agent_definition__agent_name__regex=pattern)
                )

            # Apply status filter if provided
            if status_filter:
                test_executions = test_executions.filter(status=status_filter)

            # Order by creation date (newest first)
            test_executions = test_executions.order_by("-created_at")

            # Apply pagination
            paginator = ExtendedPageNumberPagination()
            result_page = paginator.paginate_queryset(test_executions, request)

            # Fetch at most a bounded slice of calls per execution on this page,
            # without loading transcripts, so both DB reads and error-localizer
            # lookups stay bounded regardless of run size.
            for_agent = getattr(request, "mcp_response", False)
            max_calls_per_execution = 0 if for_agent else 25
            page_exec_ids = [te.id for te in (result_page or ())]
            calls_by_exec: dict[Any, list[CallExecution]] = {}
            call_counts_by_exec: dict[Any, dict[str, Any]] = {}
            if page_exec_ids:
                # Exact per-execution counts over every visible call (the
                # manager drops soft-deleted calls, as the serializer's own
                # aggregate does), in one grouped query for the page.
                call_counts_by_exec = {
                    row["test_execution_id"]: row
                    for row in CallExecution.objects.filter(
                        test_execution_id__in=page_exec_ids
                    )
                    .order_by()
                    .values("test_execution_id")
                    .annotate(
                        calls_total=Count("id"),
                        calls_pending=Count(
                            "id", filter=Q(status=CallExecution.CallStatus.PENDING)
                        ),
                        calls_queued=Count(
                            "id",
                            filter=Q(status=CallExecution.CallStatus.REGISTERED),
                        ),
                        calls_connected=Count("id", filter=Q(duration_seconds__gt=0)),
                    )
                }
                ranked_calls = (
                    CallExecution.objects.filter(test_execution_id__in=page_exec_ids)
                    .select_related("scenario")
                    .annotate(
                        _row_num=Window(
                            expression=RowNumber(),
                            partition_by=[F("test_execution_id")],
                            order_by=[F("created_at").desc(), F("id").desc()],
                        )
                    )
                    .filter(_row_num__lte=max_calls_per_execution)
                    .order_by("test_execution_id", "-created_at", "-id")
                )
                for call in ranked_calls:
                    call.__dict__["visible_transcripts"] = []
                    calls_by_exec.setdefault(call.test_execution_id, []).append(call)
            for te in result_page or ():
                counts = call_counts_by_exec.get(te.id, {})
                te.__dict__.update(
                    _calls_total=counts.get("calls_total", 0),
                    _calls_pending=counts.get("calls_pending", 0),
                    _calls_queued=counts.get("calls_queued", 0),
                    _calls_connected=counts.get("calls_connected", 0),
                )
                te.__dict__["_prefetched_objects_cache"] = {
                    **getattr(te, "_prefetched_objects_cache", {}),
                    "calls": calls_by_exec.get(te.id, []),
                }

            # Serialize the data. Whether each run keeps recordings is asked
            # for the page at once; the nested calls read the shared answer.
            # Where that cannot be answered, the page is not served.
            context = _recording_verdict(
                recordings_kept_context_for_test_executions, result_page
            )
            page_call_ids = [
                call.id for te in (result_page or ()) for call in te.calls.all()
            ]
            context["error_localizer_tasks_by_call"] = (
                list_error_localizer_tasks_for_call_executions(
                    page_call_ids, workspace=None
                )
            )
            serializer = TestExecutionSerializer(
                result_page,
                many=True,
                context=context,
            )

            # Return paginated response
            rows: Any = serializer.data
            if for_agent:
                # list_run_calls has the calls; ten runs of them outgrow the MCP limit.
                rows = [
                    {name: value for name, value in row.items() if name != "calls"}
                    for row in rows
                ]
            return paginator.get_paginated_response(rows)

        except NotFound:
            raise
        except RecordingVerdictUnavailable:
            return _recording_verdict_unavailable_response()
        except Exception as e:
            return _gm.internal_server_error_response(
                f"Failed to retrieve test executions: {str(e)}"
            )


class CallExecutionAPIView(APIView):
    """
    API View to list call executions for an organization with pagination and search
    """

    permission_classes = [IsAuthenticated]

    @validated_request(
        query_serializer=CallExecutionFilterSerializer,
        responses={
            200: CallExecutionSerializer(many=True),
            404: CallExecutionErrorResponseSerializer,
            500: CallExecutionErrorResponseSerializer,
        },
        reject_unknown_fields=True,
    )
    def get(self, request, *args, **kwargs):
        """
        Get paginated list of call executions for the user's organization
        Query Parameters:
        - search: search string to filter call executions by phone number or scenario name
        - status: filter by call status
        - test_execution_id: filter by specific test execution
        - limit: number of items per page (default: 10)
        - page: page number (default: 1)
        """
        try:
            # Get the organization of the logged-in user
            user_organization = request_organization(request)

            if not user_organization:
                return _gm.not_found("Organization not found for the user.")

            query_data = request.validated_query_data
            search_query = query_data.get("search", "").strip()
            status_filter = query_data.get("status", "").strip()
            test_execution_id = (
                str(query_data["test_execution_id"])
                if query_data.get("test_execution_id")
                else ""
            )

            # Filter call executions by organization and workspace
            call_executions = (
                CallExecution.objects.filter(
                    run_test_workspace_filter(request, "test_execution__run_test"),
                    test_execution__run_test__organization=user_organization,
                    test_execution__run_test__deleted=False,
                    simulation_call_type=CallExecution.SimulationCallType.VOICE,
                )
                .select_related(
                    "test_execution", "test_execution__run_test", "scenario"
                )
                .prefetch_related(visible_transcripts_prefetch())
            )

            # Apply search filter if search query is provided
            if search_query:
                pattern = rf"(?i){re.escape(search_query)}"
                call_executions = call_executions.filter(
                    models.Q(phone_number__regex=pattern)
                    | scenario_name_q("regex", pattern)
                )

            # Apply status filter if provided
            if status_filter:
                call_executions = call_executions.filter(status=status_filter)

            # Apply test execution filter if provided
            if test_execution_id:
                call_executions = call_executions.filter(
                    test_execution_id=test_execution_id
                )

            # Stable creation-time ordering so eval-only reruns that advance
            # updated_at do not omit or duplicate calls across paginated reads.
            call_executions = call_executions.order_by("-created_at", "-id")

            # Apply pagination
            paginator = ExtendedPageNumberPagination()
            result_page = paginator.paginate_queryset(call_executions, request)

            # Serialize the data. The page's rows can belong to several run
            # tests: whether each keeps recordings is asked for all at once.
            # Where that cannot be answered, the page is not served.
            context = _recording_verdict(recordings_kept_context, result_page)
            context["error_localizer_tasks_by_call"] = (
                list_error_localizer_tasks_for_call_executions(
                    [call.id for call in (result_page or ())], workspace=None
                )
            )
            serializer = CallExecutionSerializer(
                result_page,
                many=True,
                context=context,
            )

            # Return paginated response
            return paginator.get_paginated_response(serializer.data)

        except NotFound:
            raise
        except RecordingVerdictUnavailable:
            return _recording_verdict_unavailable_response()
        except Exception as e:
            return _gm.internal_server_error_response(
                f"Failed to retrieve call executions: {str(e)}"
            )


def _flat_kpi_evals(
    values: dict[tuple[str, str, str], object], system_keys: set[str]
) -> dict[str, object]:
    """Keep each binding's preferred key unless a system KPI or another eval owns it."""

    def project(key: str) -> str:
        # Run detail's canonicalKeys hides the underscore-to-camel projection of each key.
        return re.sub(r"_([a-z0-9])", lambda match: match[1].upper(), key)

    natural = {name for name, _, _ in values}
    # A name equal to another name's projection (tier1 for tier_1) would be hidden.
    hidden = {project(key) for key in natural if project(key) != key} & natural
    if len(natural) == len(values) and natural.isdisjoint(system_keys) and not hidden:
        return {name: value for (name, _, _), value in values.items()}

    reserved = natural | system_keys
    reserved_projections = {project(key) for key in reserved}
    used = system_keys.copy()
    priority = {"score": 0, "numeric": 1, "distribution": 2}
    keys = {}
    for metric in sorted(values, key=lambda m: (priority[m[2]], m[1], m[0])):
        name, binding_id, _ = metric
        key = name
        if key in used or key in hidden:
            key = f"{name}__{binding_id}"
            while (
                key in reserved
                or key in reserved_projections
                or project(key) in reserved
            ):
                key += "_"
            reserved.add(key)
            reserved_projections.add(project(key))
        keys[metric] = key
        used.add(key)
    return {keys[metric]: value for metric, value in values.items()}


_FINISHED_EXECUTION_STATUSES = (
    TestExecution.ExecutionStatus.COMPLETED,
    TestExecution.ExecutionStatus.FAILED,
    TestExecution.ExecutionStatus.CANCELLED,
)


class RunTestKPIsView(APIView):
    """
    API View to get combined KPI values for a specific run test
    """

    permission_classes = [IsAuthenticated]

    @swagger_auto_schema(
        responses={
            200: RunTestKPIsResponseSerializer,
            404: ErrorResponseSerializer,
            500: ErrorResponseSerializer,
        },
    )
    def get(self, request, test_execution_id, *args, **kwargs):
        """
        Get combined KPI values for a specific run test
        Returns: Total Calls, Success Rate, Avg Score, Avg Response, Avg Accuracy, Avg Sentiment
        """
        try:
            # Get the organization of the logged-in user
            user_organization = request_organization(request)

            if not user_organization:
                return _gm.not_found("Organization not found for the user.")

            # Get the run test
            test_executor = get_object_or_404(
                TestExecution,
                run_test_workspace_filter(request, "run_test"),
                id=test_execution_id,
                run_test__organization=user_organization,
                run_test__deleted=False,
            )

            # Get agent type from the test execution's historical data
            run_test = test_executor.run_test
            agent_version = test_executor.agent_version
            agent_definition = test_executor.agent_definition

            is_inbound = None
            if agent_version:
                # Use snapshot for historical agent type
                snapshot = agent_version.configuration_snapshot or {}
                agent_type = (
                    snapshot.get("agent_type")
                    or (
                        agent_version.agent_definition.agent_type
                        if agent_version.agent_definition
                        else None
                    )
                    or (agent_definition.agent_type if agent_definition else None)
                    or AgentDefinition.AgentTypeChoices.VOICE
                )
                is_inbound = snapshot.get("inbound")
            elif agent_definition:
                agent_type = agent_definition.agent_type
                is_inbound = agent_definition.inbound
            elif run_test.agent_definition:
                # Fallback to run_test's agent_definition for legacy executions
                agent_type = run_test.agent_definition.agent_type
                is_inbound = run_test.agent_definition.inbound
            else:
                # Prompt-based simulations are always TEXT/chat type
                agent_type = AgentDefinition.AgentTypeChoices.TEXT
            is_chat = agent_type == AgentDefinition.AgentTypeChoices.TEXT

            # --- Single SQL query for all counts + metric averages ---
            kpi_query, kpi_params = get_kpi_metrics_query(test_execution_id)
            with connection.cursor() as cursor:
                cursor.execute(kpi_query, kpi_params)
                columns = [col[0] for col in cursor.description]
                row = cursor.fetchone()
            metrics = dict(zip(columns, row, strict=False)) if row else {}

            total_calls = metrics.get("total_calls", 0) or 0
            pending_calls = metrics.get("pending_calls", 0) or 0
            queued_calls = metrics.get("queued_calls", 0) or 0
            failed_calls = metrics.get("failed_calls", 0) or 0
            calls_attempted = total_calls - pending_calls - queued_calls

            if is_chat:
                connected_calls = metrics.get("completed_calls", 0) or 0
                calls_connected_percentage = (
                    round((connected_calls / total_calls * 100), 1)
                    if total_calls > 0
                    else 0
                )
            else:
                connected_calls = metrics.get("connected_voice_calls", 0) or 0
                calls_connected_percentage = (
                    round((connected_calls / calls_attempted * 100), 2)
                    if calls_attempted > 0
                    else 0.0
                )

            total_duration = metrics.get("total_duration", 0) or 0
            avg_score = float(metrics.get("avg_score") or 0)
            avg_response = float(metrics.get("avg_response") or 0)

            # Voice metrics
            avg_agent_latency = float(metrics.get("avg_agent_latency") or 0)
            avg_user_interruption_count = float(
                metrics.get("avg_user_interruption_count") or 0
            )
            avg_user_interruption_rate = float(
                metrics.get("avg_user_interruption_rate") or 0
            )
            avg_user_wpm = float(metrics.get("avg_user_wpm") or 0)
            avg_bot_wpm = float(metrics.get("avg_bot_wpm") or 0)
            avg_talk_ratio = float(metrics.get("avg_talk_ratio") or 0)
            avg_ai_interruption_count = float(
                metrics.get("avg_ai_interruption_count") or 0
            )
            avg_ai_interruption_rate = float(
                metrics.get("avg_ai_interruption_rate") or 0
            )
            avg_stop_time_after_interruption = float(metrics.get("avg_stop_time") or 0)

            # Talk percentages from talk ratio
            if avg_talk_ratio > 0:
                agent_talk_percentage = round(
                    (avg_talk_ratio / (avg_talk_ratio + 1)) * 100, 1
                )
                customer_talk_percentage = round((1 / (avg_talk_ratio + 1)) * 100, 1)
            else:
                agent_talk_percentage = 0.0
                customer_talk_percentage = 0.0

            # Chat metrics
            avg_total_tokens = float(metrics.get("avg_total_tokens") or 0)
            avg_input_tokens = float(metrics.get("avg_input_tokens") or 0)
            avg_output_tokens = float(metrics.get("avg_output_tokens") or 0)
            avg_chat_latency_ms = float(metrics.get("avg_chat_latency_ms") or 0)
            avg_turn_count = float(metrics.get("avg_turn_count") or 0)
            avg_csat_score = float(metrics.get("avg_csat_score") or 0)

            # --- Eval metrics: each cell graded as run results grade it ---
            # The same calls get_kpi_metrics_query reads above.
            eval_rows = kpi_eval_rows(
                test_executor,
                CallExecution.objects.filter(test_execution=test_executor),
            )

            # Assemble eval averages from the graded rows
            eval_metrics: dict[tuple[str, str, str], object] = {}
            choice_counts: dict[tuple[str, str], dict[str, int]] = {}

            for (
                metric_id,
                metric_name,
                output_type,
                avg_value,
                choice_value,
                choice_count,
            ) in eval_rows:
                name = metric_name.lower().replace(" ", "_")
                if output_type in ("Pass/Fail", "score"):
                    eval_metrics[f"avg_{name}", metric_id, "score"] = (
                        float(avg_value) if avg_value is not None else None
                    )
                elif output_type == "choices":
                    if choice_value is None and avg_value is not None:
                        eval_metrics[f"avg_{name}", metric_id, "numeric"] = float(
                            avg_value
                        )
                    else:
                        # Even a fully errored binding gets a zeroed chart with its labels.
                        counts = choice_counts.setdefault((metric_id, name), {})
                        if choice_value is not None:
                            counts[choice_value.lower()] = choice_count

            # Label lists come from this run test's live configs, by id; any
            # other key shows the labels its cells hold.
            if choice_counts:
                simulate_eval_configs = SimulateEvalConfig.objects.filter(
                    run_test_id=test_executor.run_test_id, deleted=False
                ).select_related("eval_template")
                config_choices_map = {}
                for sec in simulate_eval_configs:
                    binding_config = sec.config or {}
                    runtime_config = binding_config.get(
                        "run_config"
                    ) or binding_config.get("config", {})
                    choices = (
                        runtime_config.get("choices")
                        or sec.eval_template.choices
                        or list((sec.eval_template.choice_scores or {}).keys())
                    )
                    if choices:
                        config_choices_map[str(sec.id)] = choices

                for (metric_id, name), counts in choice_counts.items():
                    choices_list = config_choices_map.get(metric_id) or list(counts)
                    field = (name, metric_id, "distribution")
                    if choices_list:
                        eval_metrics[field] = {
                            **{
                                str(c): counts.get(str(c).lower(), 0)
                                for c in choices_list
                            },
                            "choices": choices_list,
                        }
                    else:
                        eval_metrics[field] = counts

            # --- Scenario graphs ---
            scenario_graphs = {}
            unique_scenarios = (
                CallExecution.objects.filter(test_execution_id=test_execution_id)
                .values_list("scenario_id", flat=True)
                .distinct()
            )

            if unique_scenarios:
                latest_graphs = (
                    ScenarioGraph.objects.filter(
                        scenario_id__in=unique_scenarios, is_active=True
                    )
                    .distinct("scenario_id")
                    .order_by("scenario_id", "-created_at")
                )

                for graph in latest_graphs:
                    scenario_id = str(graph.scenario_id)
                    scenario_graphs[scenario_id] = (
                        graph.graph_config.get("graph_data", {})
                        if graph.graph_config
                        else {}
                    )

                for scenario_id in unique_scenarios:
                    if str(scenario_id) not in scenario_graphs:
                        scenario_graphs[str(scenario_id)] = {}

            # How many scenarios the run covered. A hosted environment's run holds one suite
            # scenario whose cases are its scenarios, each call recording its case key; a native
            # run's scenarios are the run's own, so it reports none here and keeps that count.
            harness_keys = {
                key
                for key in CallExecution.objects.filter(
                    test_execution_id=test_execution_id
                ).values_list("call_metadata__harness_scenario_key", flat=True)
                if key
            }
            scenario_count = len(harness_keys) or None
            if scenario_count is None:
                # A hosted run whose calls have not been made yet: its job knows how many scenarios it runs.
                scenario_count = planned_scenario_count(test_execution_id)

            include_debug_counts = str(
                request.query_params.get("include_debug_counts", "true")
            ).strip().lower() not in {"0", "false", "no"}
            compute_debug_counts = (
                include_debug_counts
                and test_executor.status in _FINISHED_EXECUTION_STATUSES
            )

            # Prepare response
            kpi_data = {
                "total_calls": total_calls,
                "scenario_count": scenario_count,
                # When this run started: the run header's "Run Start". The run test's own creation
                # is when the test was made, the same for every run of it.
                "started_at": test_executor.started_at,
                # The run's COMPLETED-status call count, for both modalities.
                # `connected_calls` above is not a stand-in: on a chat run it is
                # this same column, but on a voice run it is
                # `connected_voice_calls` (`duration_seconds > 0`) -- a
                # different filter. `total_calls` counts every status and is a
                # different number too.
                "completed_calls": metrics.get("completed_calls", 0) or 0,
                "avg_score": avg_score,
                "avg_response": avg_response,
                "calls_attempted": calls_attempted,
                "connected_calls": connected_calls,
                "calls_connected_percentage": calls_connected_percentage,
                "scenario_graphs": scenario_graphs,
                "agent_type": agent_type,
                "is_inbound": is_inbound,
                # Conversation metrics averages (voice)
                "avg_agent_latency": avg_agent_latency,
                "avg_user_interruption_count": avg_user_interruption_count,
                "avg_user_interruption_rate": avg_user_interruption_rate,
                "avg_user_wpm": avg_user_wpm,
                "avg_bot_wpm": avg_bot_wpm,
                "avg_talk_ratio": avg_talk_ratio,
                "avg_ai_interruption_count": avg_ai_interruption_count,
                "avg_ai_interruption_rate": avg_ai_interruption_rate,
                "avg_stop_time_after_interruption": avg_stop_time_after_interruption,
                # Talk percentages (voice)
                "agent_talk_percentage": agent_talk_percentage,
                "customer_talk_percentage": customer_talk_percentage,
                # Chat metrics averages
                "avg_total_tokens": avg_total_tokens,
                "avg_input_tokens": avg_input_tokens,
                "avg_output_tokens": avg_output_tokens,
                "avg_chat_latency_ms": avg_chat_latency_ms,
                "avg_turn_count": avg_turn_count,
                "avg_csat_score": avg_csat_score,
                "failed_calls": failed_calls if failed_calls else 0,
                # Debug failures' own counts, read once the run finishes; a live
                # run's would change, so they are not counted on every poll. The
                # connected count is the rule's: per call and live calls only,
                # which `connected_calls` above is not.
                "debug_failures_connected_calls": (
                    connected_call_count(test_executor)
                    if compute_debug_counts
                    else None
                ),
                "failing_calls": (
                    failing_call_count(test_executor) if compute_debug_counts else None
                ),
                # Debug failures opens a run's earlier analysis even when the rule
                # would refuse a new one.
                "has_debug_failures_analysis": (
                    has_debug_failures_analysis(test_executor)
                    if compute_debug_counts
                    else None
                ),
                "total_duration": total_duration,
                "skipped_dataset_row_count": _skipped_dataset_row_count(
                    test_executor.execution_metadata
                ),
            }

            # Add evaluation averages to response
            kpi_data.update(_flat_kpi_evals(eval_metrics, set(kpi_data)))

            return Response(kpi_data, status=status.HTTP_200_OK)

        except Http404:
            return _gm.not_found("Test execution not found.")
        except Exception as e:
            logger.error("run_test_kpis_failed", error_type=type(e).__name__)
            return _gm.internal_server_error_response("Failed to retrieve KPI data.")


class RunTestCallExecutionsView(APIView):
    """
    API View to retrieve all call executions for a specific run test with pagination and search
    """

    permission_classes = [IsAuthenticated]

    @swagger_auto_schema(
        responses={
            200: RunTestCallExecutionsResponseSerializer,
            404: CallExecutionErrorResponseSerializer,
            500: CallExecutionErrorResponseSerializer,
        },
    )
    def get(self, request, run_test_id, *args, **kwargs):
        """
        Get all call executions for a specific run test with pagination and search
        Query Parameters:
        - search: search string to filter call executions by phone number or scenario name
        - status: filter by call execution status
        - limit: number of call executions per page (default: 10)
        - page: page number for call executions (default: 1)
        """
        try:
            # Get the organization of the logged-in user
            user_organization = request_organization(request)

            if not user_organization:
                return _gm.not_found("Organization not found for the user.")

            # Get the run test
            run_test = get_object_or_404(
                _readable_run_tests(request, user_organization),
                id=run_test_id,
            )

            # Get query parameters for call executions
            search_query = request.query_params.get("search", "").strip()
            status_filter = request.query_params.get("status", "").strip()

            execution_ids = list(
                user_executions()
                .filter(run_test=run_test)
                .order_by()
                .values_list("id", flat=True)
            )

            # Get pagination parameters
            try:
                raw_limit = int(request.query_params.get("limit", 10))
            except (ValueError, TypeError):
                return _gm.bad_request("limit must be an integer.")
            try:
                raw_page = int(request.query_params.get("page", 1))
            except (ValueError, TypeError):
                return _gm.bad_request("page must be an integer.")
            page_size = max(1, min(raw_limit, RUN_CALL_EXECUTIONS_MAX_LIMIT))
            page_number = max(1, raw_page)
            offset = (page_number - 1) * page_size

            # Get SQL query and params for pagination
            union_query, union_params = (
                get_combined_call_executions_and_snapshots_query(
                    execution_ids=execution_ids,
                    search_pattern=search_query,
                    status_filter=status_filter,
                    page_size=page_size,
                    offset=offset,
                )
            )

            # Execute the pagination query
            with connection.cursor() as cursor:
                cursor.execute(union_query, union_params)
                paginated_items = cursor.fetchall()

            # Get total count for pagination metadata
            count_query, count_params = (
                get_combined_call_executions_and_snapshots_count_query(
                    execution_ids=execution_ids,
                    search_pattern=search_query,
                    status_filter=status_filter,
                )
            )

            with connection.cursor() as cursor:
                cursor.execute(count_query, count_params)
                total_items = cursor.fetchone()[0]

            # Process paginated items to get full data
            results = []
            call_exec_ids = []
            snapshot_ids = []

            # Separate IDs by type for batch loading
            for item in paginated_items:
                (
                    item_id,
                    timestamp,
                    item_type,
                    item_status,
                    phone_number,
                    scenario_id,
                    test_execution_id,
                ) = item
                if item_type == "call_execution":
                    call_exec_ids.append(item_id)
                else:
                    snapshot_ids.append(item_id)

            # Batch load call executions
            call_executions_dict = {}
            if call_exec_ids:
                call_execs = (
                    CallExecution.objects.filter(id__in=call_exec_ids)
                    .annotate(result_provider=call_agent_provider_expression())
                    .select_related(
                        "scenario",
                        "test_execution",
                        "test_execution__simulator_agent",
                        "test_execution__agent_definition",
                        "test_execution__run_test",
                        "test_execution__run_test__agent_definition",
                    )
                    .prefetch_related(
                        Prefetch(
                            "chat_messages",
                            queryset=ChatMessageModel.objects.order_by("created_at"),
                        ),
                        visible_transcripts_prefetch(),
                    )
                )

                for call_exec in call_execs:
                    call_executions_dict[str(call_exec.id)] = call_exec

            # Batch load snapshots
            snapshots_dict = {}
            if snapshot_ids:
                snapshots = (
                    CallExecutionSnapshot.objects.filter(id__in=snapshot_ids)
                    .select_related(
                        "call_execution",
                        "call_execution__scenario",
                        "call_execution__test_execution",
                        "call_execution__test_execution__simulator_agent",
                        "call_execution__test_execution__agent_definition",
                        "call_execution__test_execution__agent_version",
                        "call_execution__test_execution__run_test",
                        "call_execution__test_execution__run_test__agent_definition",
                        "call_execution__agent_version",
                    )
                    .prefetch_related(
                        Prefetch(
                            "call_execution__chat_messages",
                            queryset=ChatMessageModel.objects.order_by("created_at"),
                        ),
                        visible_transcripts_prefetch("call_execution__transcripts"),
                    )
                )

                for snapshot in snapshots:
                    snapshots_dict[str(snapshot.id)] = snapshot

            # One config map for the whole page, not one query per row: union
            # every eval id this page's call-execution and snapshot rows
            # reference into a single ``build_eval_configs_map`` call, then
            # reuse the result below. ``build_eval_configs_map`` only reads
            # ``call_execution.eval_outputs``, so a duck-typed
            # ``SimpleNamespace`` holding the union is enough.
            merged_eval_outputs = {}
            for call_exec in call_executions_dict.values():
                merged_eval_outputs.update(call_exec.eval_outputs or {})
            for snapshot in snapshots_dict.values():
                merged_eval_outputs.update(snapshot.eval_outputs or {})
            page_eval_configs_map = build_eval_configs_map(
                SimpleNamespace(eval_outputs=merged_eval_outputs)
            )
            page_calls = [
                *call_executions_dict.values(),
                *(snapshot.call_execution for snapshot in snapshots_dict.values()),
            ]
            # Whether each row's run keeps recordings, asked for the whole
            # page at once and shared by every serializer below. Where that
            # cannot be answered, the page is not served.
            recordings_memo = _recording_verdict(prime_recordings_kept, page_calls)
            page_detail_context = build_call_detail_page_context(
                page_calls,
                include_row_session_ids=False,
                include_snapshots=False,
            )
            call_serializer_context = {
                **page_detail_context,
                "eval_configs": page_eval_configs_map,
                "mark_removed_only": True,
                RECORDINGS_KEPT_CONTEXT_KEY: recordings_memo,
            }
            snapshot_call_context = {
                **page_detail_context,
                RECORDINGS_KEPT_CONTEXT_KEY: recordings_memo,
            }

            # Process items in original order
            for item in paginated_items:
                (
                    item_id,
                    timestamp,
                    item_type,
                    item_status,
                    phone_number,
                    scenario_id,
                    test_execution_id,
                ) = item
                if item_type == "call_execution":
                    call_exec = call_executions_dict.get(str(item_id))
                    if call_exec:
                        # Same map the call-details view builds, so a removed
                        # eval's verdict gets the "removed" key here too.
                        # ``mark_removed_only`` keeps every other effect of
                        # passing ``eval_configs`` switched off, so this
                        # surface's shape stays unchanged except for that key.
                        serializer = CallExecutionDetailSerializer(
                            call_exec,
                            context=call_serializer_context,
                        )
                        call_data = serializer.data
                        call_data["is_snapshot"] = False
                        # Remove rerun_snapshots since we're flattening
                        if "rerun_snapshots" in call_data:
                            del call_data["rerun_snapshots"]
                        if not call_recordings_kept(call_exec, recordings_memo):
                            # The call's own recordings, those of its provider
                            # data and metadata included, are left out of the
                            # row under any key too.
                            _withhold_row_recordings(call_data, call_exec)
                        results.append(call_data)

                else:  # snapshot
                    snapshot = snapshots_dict.get(str(item_id))
                    if snapshot:
                        # Get the original call execution for the non-eval
                        # keys _convert_snapshot_to_call_execution reads
                        # (scenario, customer_name, ...). No eval_configs
                        # context here: this serializer call's own
                        # eval_outputs/eval_metrics are discarded below --
                        # the snapshot's own eval_outputs is marked
                        # separately, from the page-level map above.
                        original_call_exec = snapshot.call_execution
                        serializer = CallExecutionDetailSerializer(
                            original_call_exec,
                            context=snapshot_call_context,
                        )
                        original_data = serializer.data

                        # Convert snapshot to call execution format
                        snapshot_data = self._convert_snapshot_to_call_execution(
                            CallExecutionSnapshotSerializer(
                                snapshot,
                                context={RECORDINGS_KEPT_CONTEXT_KEY: recordings_memo},
                            ).data,
                            original_data,
                            page_eval_configs_map,
                        )
                        if not call_recordings_kept(
                            original_call_exec, recordings_memo
                        ):
                            # A snapshot is a copy of its call: the call's own
                            # recordings and the snapshot's are left out of
                            # the row under any key too. ``recordings`` keeps
                            # its shape, with no URL in it.
                            recordings = snapshot_data["recordings"]
                            _withhold_row_recordings(
                                snapshot_data, original_call_exec, snapshot
                            )
                            snapshot_data["recordings"] = without_urls(recordings)
                        results.append(snapshot_data)

            # Create paginated response
            has_next = offset + page_size < total_items
            has_previous = page_number > 1

            # Calculate total pages

            total_pages = math.ceil(total_items / page_size) if page_size > 0 else 1

            # Build pagination URLs
            base_url = request.build_absolute_uri(request.path)

            # Get all query params
            query_params = request.query_params.dict()

            # Build next URL
            next_url = None
            if has_next:
                next_params = query_params.copy()
                next_params["page"] = page_number + 1
                next_url = f"{base_url}?{urlencode(next_params)}"

            # Build previous URL
            previous_url = None
            if has_previous:
                prev_params = query_params.copy()
                prev_params["page"] = page_number - 1 if page_number > 2 else 1
                # Remove page param if going back to page 1
                if page_number - 1 == 1:
                    prev_params.pop("page", None)
                previous_url = f"{base_url}?{urlencode(prev_params)}"

            response_data = {
                "count": total_items,
                "next": next_url,
                "previous": previous_url,
                "results": results,
                "total_pages": total_pages,
                "current_page": page_number,
            }

            return Response(response_data, status=status.HTTP_200_OK)

        except Http404:
            return _gm.not_found("Run test not found")
        except RecordingVerdictUnavailable:
            return _recording_verdict_unavailable_response()
        except Exception as e:
            return _gm.internal_server_error_response(
                f"Failed to retrieve call executions: {str(e)}"
            )

    def _convert_snapshot_to_call_execution(
        self, snapshot, original_call_exec, eval_configs_map
    ):
        """Convert a snapshot to call execution format for API response.

        ``eval_configs_map`` is the page-level map built once in ``get`` --
        a snapshot has no dedicated serializer method for ``eval_outputs``,
        so the removed marker is stamped here, directly on the snapshot's own
        raw stored shape (not the same shape ``CallExecutionDetailSerializer``
        returns for a live call execution's ``eval_outputs`` -- pre-existing).
        """
        # Create a call execution object from snapshot data
        snapshot_as_call_exec = {
            # Use snapshot ID as the call execution ID
            "id": snapshot["id"],
            "timestamp": snapshot["snapshot_timestamp"],
            "call_type": snapshot.get("call_type", "Outbound"),
            "status": snapshot.get("status", "completed"),
            "duration": snapshot.get("duration_seconds"),
            "transcript": snapshot.get("transcripts", []),
            "scenario": original_call_exec["scenario"],
            "overall_score": snapshot.get("overall_score"),
            "response_time": snapshot.get("response_time_ms"),
            "audio_url": snapshot.get("recording_url"),
            "customer_name": snapshot.get("customer_number")
            or original_call_exec["customer_name"],
            "eval_outputs": self._mark_removed_evals(
                snapshot.get("eval_outputs", {}), eval_configs_map
            ),
            "eval_metrics": {},  # Will be populated by serializer
            "scenario_columns": original_call_exec["scenario_columns"],
            "error_localizer_tasks": [],  # Snapshots don't have error localizer tasks
            "ended_reason": snapshot.get("ended_reason"),
            "agent_definition_used_name": original_call_exec[
                "agent_definition_used_name"
            ],
            "agent_definition_used_id": original_call_exec["agent_definition_used_id"],
            "call_summary": snapshot.get("call_summary"),
            "recordings": {
                "mono": {
                    "combined_url": snapshot.get("recording_url"),
                    "customer_url": None,
                    "assistant_url": None,
                },
                "stereo_url": snapshot.get("stereo_recording_url"),
            },
            "scenario_id": original_call_exec["scenario_id"],
            "avg_agent_latency": snapshot.get("avg_agent_latency_ms"),
            "user_interruption_count": snapshot.get("user_interruption_count"),
            "user_interruption_rate": snapshot.get("user_interruption_rate"),
            "user_wpm": snapshot.get("user_wpm"),
            "bot_wpm": snapshot.get("bot_wpm"),
            "talk_ratio": snapshot.get("talk_ratio"),
            "ai_interruption_count": snapshot.get("ai_interruption_count"),
            "ai_interruption_rate": snapshot.get("ai_interruption_rate"),
            "avg_stop_time_after_interruption": snapshot.get(
                "avg_stop_time_after_interruption_ms"
            ),
            # Add snapshot metadata
            "is_snapshot": True,
            "snapshot_timestamp": snapshot["snapshot_timestamp"],
            "rerun_type": snapshot["rerun_type"],
            "original_call_execution_id": original_call_exec["id"],
        }

        return snapshot_as_call_exec

    @staticmethod
    def _mark_removed_evals(eval_outputs, eval_configs_map):
        """Copy of ``eval_outputs`` with ``"removed": True`` stamped on any
        row whose config was soft-deleted. Never mutates the stored dict --
        mirrors ``CallExecutionDetailSerializer.get_eval_outputs``'s marker,
        applied here because a snapshot row has no serializer method of its
        own for this field.

        Each row is deep-copied, not shallow-copied: a shallow ``dict(...)``
        would share any nested dict/list with the caller's stored object, so
        a later in-place edit of the returned row could reach back into it.
        """
        if not eval_outputs:
            return eval_outputs
        marked = {}
        for eval_id, eval_data in eval_outputs.items():
            if isinstance(eval_data, dict):
                eval_data = copy.deepcopy(eval_data)
                if getattr(eval_configs_map.get(eval_id), "deleted", False):
                    eval_data["removed"] = True
            marked[eval_id] = eval_data
        return marked


class ExecutionStatusOnlyView(APIView):
    permission_classes = [IsAuthenticated]

    @swagger_auto_schema(
        responses={200: ExecutionStatusOnlySerializer, 404: ErrorResponseSerializer}
    )
    def get(self, request, test_execution_id):
        """Read this execution's grading status without loading call results."""
        organization = request_organization(request)
        if not organization:
            return _gm.not_found("Organization not found for the user.")

        try:
            execution = get_object_or_404(
                user_executions().only("status"),
                run_test_workspace_filter(request, "run_test"),
                pk=test_execution_id,
                run_test__organization=organization,
                run_test__deleted=False,
            )
        except Http404:
            return _gm.not_found("Test execution not found")
        return Response({"status": execution.status})


def _save_column_order(
    test_execution: TestExecution,
    column_order: list[Any],
    *,
    mark_provider: bool = False,
    touch_updated_at: bool = False,
) -> None:
    """Store ``column_order`` (and the ``Provider`` flag when asked) on the
    execution's row as it is now, leaving its other metadata keys alone.

    The instance may have been loaded before a runner stamped another key, such
    as ``result_sink``; saving that stale copy whole would drop the stamp. Call
    only on an execution already found within the caller's scope.
    """
    update_fields = ["execution_metadata"]
    if touch_updated_at:
        update_fields.append("updated_at")
    with transaction.atomic():
        current = (
            TestExecution.all_objects.select_for_update()
            .only("execution_metadata")
            .get(pk=test_execution.pk)
        )
        stored = current.execution_metadata
        metadata = dict(stored) if isinstance(stored, dict) else {}
        metadata["column_order"] = column_order
        if mark_provider:
            metadata["Provider"] = True
        current.execution_metadata = metadata
        current.save(update_fields=update_fields)
    test_execution.execution_metadata = metadata


class TestExecutionDetailView(APIView):
    """
    API View to retrieve a specific test execution with all its details and paginated call executions
    """

    permission_classes = [IsAuthenticated]
    utils = TestExecutionUtils()

    @validated_request(
        query_serializer=ExecutionDetailQuerySerializer,
        responses={
            200: TestExecutionDetailResponseSerializer,
            404: ErrorResponseSerializer,
            500: ErrorResponseSerializer,
        },
        reject_unknown_fields=True,
    )
    def get(self, request, test_execution_id, *args, **kwargs):
        """
        Get a specific test execution with all its details and paginated call executions
        Query Parameters:
        - search: search string to filter call executions
        - page: page number for call executions (default: 1)
        - filters: JSON array of filter objects
        - row_groups: JSON array of column IDs to group by
        - group_keys: JSON array of group keys
        """
        try:
            # Get the organization of the logged-in user
            user_organization = request_organization(request)

            if not user_organization:
                return _gm.not_found("Organization not found for the user.")

            query_data = request.validated_query_data
            search_query = query_data.get("search", "").strip()
            filters = query_data.get("filters", [])
            row_groups = query_data.get("row_groups", [])
            group_keys = query_data.get("group_keys", [])

            # Get the test execution
            # select_related("run_test") loads the already-JOINed run_test row in the
            # same query so later test_execution.run_test access does not fire a
            # separate simulate_run_test SELECT. Fixes CORE-BACKEND-10G3.
            test_execution = get_object_or_404(
                TestExecution.objects.select_related(
                    "run_test",
                    "run_test__agent_definition",
                    "agent_version",
                    "agent_version__agent_definition",
                    "agent_definition",
                ),
                run_test_workspace_filter(request, "run_test"),
                id=test_execution_id,
                run_test__organization=user_organization,
                run_test__deleted=False,
            )

            # Get call executions for this test execution
            call_executions = (
                CallExecution.objects.filter(test_execution=test_execution)
                .annotate(result_provider=call_agent_provider_expression())
                .select_related(
                    "scenario",
                    "test_execution",
                    "test_execution__simulator_agent",
                    "test_execution__agent_definition",
                    "test_execution__run_test",
                    "test_execution__run_test__agent_definition",
                )
                .prefetch_related("transcripts", "snapshots", "chat_messages")
            ).order_by("created_at")

            run_organization_id = test_execution.run_test.organization_id
            # ``all_objects``: an eval removed from the environment keeps its
            # stored verdicts and its column on this surface, marked rather
            # than hidden. ``select_related`` covers the template reads in
            # ``build_eval_column`` and in the row serializer's
            # ``template_type`` lookup. Bindings to another organization's
            # template are excluded regardless of soft-delete state so their
            # template config is never exposed by the run grid.
            from model_hub.utils.eval_template_visibility import (
                visible_eval_template_ids,
            )
            from simulate.utils.test_execution_utils import (
                eval_template_visible_to_organization,
            )

            raw_eval_configs = list(
                SimulateEvalConfig.all_objects.filter(
                    run_test=test_execution.run_test
                ).select_related("eval_template")
            )
            all_eval_configs: list[SimulateEvalConfig] = []
            hidden_eval_ids: set[str] = set()
            for config in raw_eval_configs:
                if eval_template_visible_to_organization(
                    config.eval_template, run_organization_id
                ):
                    all_eval_configs.append(config)
                else:
                    hidden_eval_ids.add(str(config.id))
            all_eval_configs_map = {
                str(config.id): config for config in all_eval_configs
            }
            # A soft-deleted template still backs this run's column, and an
            # Admin/Owner on a non-default workspace still reads the
            # organization's legacy no-workspace templates; other workspaces'
            # and organizations' templates stay hidden.
            has_global_access = bool(
                hasattr(request.user, "has_global_workspace_access")
                and request.user.has_global_workspace_access(user_organization)
            )
            visible_template_ids = visible_eval_template_ids(
                [
                    config.eval_template_id
                    for config in all_eval_configs
                    if getattr(config, "eval_template_id", None)
                ],
                user_organization.id,
                getattr(request, "workspace", None),
                has_global_workspace_access=has_global_access,
                include_deleted=True,
                include_legacy_org_level=True,
            )
            # The live-only view. The list builds a fresh column order; the map
            # is only what grouping is handed, an argument it accepts and never
            # reads. Filters deliberately resolve against every config instead.
            eval_configs = [config for config in all_eval_configs if not config.deleted]
            eval_configs_map = {str(config.id): config for config in eval_configs}

            # Get scenarios for dynamic columns
            scenarios = list(
                Scenarios.objects.filter(
                    id__in=test_execution.scenario_ids, deleted=False
                )
                .select_related("dataset")
                .order_by("name")
            )
            scenarios_map = {str(scenario.id): scenario for scenario in scenarios}

            error_messages = []

            # Get agent_type from the test execution's historical data
            agent_type = resolve_execution_agent_type(test_execution)

            evaluated_eval_ids, harness_eval_outputs = collect_execution_eval_outputs(
                test_execution
            )
            if hidden_eval_ids:
                harness_eval_outputs = {
                    k: v
                    for k, v in harness_eval_outputs.items()
                    if str(k) not in hidden_eval_ids
                }

            # Repair column_order in memory (never writes on GET)
            repair_execution_column_order(
                test_execution,
                all_eval_configs=all_eval_configs,
                eval_configs=eval_configs,
                scenarios=scenarios,
                agent_type=agent_type,
                evaluated_eval_ids=evaluated_eval_ids,
                harness_eval_outputs=harness_eval_outputs,
                organization_id=run_organization_id,
                visible_template_ids=visible_template_ids,
            )
            column_order = test_execution.execution_metadata.get("column_order") or []

            # Apply search
            call_executions = self.utils._apply_search(call_executions, search_query)

            # Apply filters. Resolved against every config the run test has
            # ever had, so a removed eval's column filters like a live one
            # instead of matching nothing.
            if filters:
                call_executions = self.utils._apply_filters(
                    call_executions,
                    filters,
                    error_messages,
                    all_eval_configs_map,
                    column_order=column_order,
                )

            # Apply grouping
            if row_groups:
                call_executions = self.utils._apply_grouping(
                    call_executions,
                    row_groups,
                    group_keys,
                    eval_configs_map,
                    column_order,
                )
                # Grouping now always returns a list, so handle pagination manually
                page = query_data.get("page", 1)
                page_size = query_data.get("limit", 30)
                start = (page - 1) * page_size
                end = start + page_size
                paginated_calls = call_executions[start:end]
                # Mirrors the dispatch in _apply_grouping. Basic groups keep the
                # request in their links; scenario dataset groups keep bare links.
                basic_grouping = not any(
                    field.startswith("scenario_") and "dataset" in field
                    for field in row_groups
                )

                def page_link(number):
                    if not basic_grouping:
                        return f"?page={number}"
                    params = request.query_params.copy()
                    params["page"] = str(number)
                    return f"?{params.urlencode()}"

                # Create a custom paginated response for grouped results
                return Response(
                    {
                        "count": len(call_executions),
                        "next": (
                            page_link(page + 1) if end < len(call_executions) else None
                        ),
                        "previous": page_link(page - 1) if page > 1 else None,
                        "results": paginated_calls,
                        "total_pages": (len(call_executions) + page_size - 1)
                        // page_size,
                        "current_page": page,
                        "column_order": column_order,
                        "error_messages": error_messages,
                    },
                    status=status.HTTP_200_OK,
                )

            # Stable creation-time ordering so eval-only reruns that advance
            # updated_at do not omit or duplicate calls across paginated reads.
            call_executions = call_executions.order_by("-created_at", "-id")

            # Apply pagination to call executions
            paginator = ExtendedPageNumberPagination()
            try:
                paginated_calls = paginator.paginate_queryset(call_executions, request)
            except NotFound:
                # Invalid page (e.g. page 2 when only 1 page exists) — return early
                total_count = call_executions.count()
                page_size = clamp_page_size(
                    request.query_params.get("limit"), default=30
                )
                total_pages = (
                    math.ceil(total_count / page_size)
                    if total_count > 0 and page_size > 0
                    else 0
                )
                return Response(
                    {
                        "count": total_count,
                        "next": None,
                        "previous": None,
                        "results": [],
                        "total_pages": total_pages,
                        "current_page": query_data.get("page", 1),
                        "column_order": column_order,
                        "error_messages": error_messages,
                        "status": test_execution.status,
                    },
                    status=status.HTTP_200_OK,
                )

            # Check if any scenario is from a replay session — only query if
            # there are scenario IDs to avoid a pointless DB hit
            is_replay = (
                bool(test_execution.scenario_ids)
                and Scenarios.objects.filter(
                    id__in=test_execution.scenario_ids,
                    deleted=False,
                    metadata__created_from="replay_session",
                ).exists()
            )

            page_detail_context = build_call_detail_page_context(
                paginated_calls or [],
                is_replay=is_replay,
            )

            el_enabled_config_ids = [
                str(cfg.id) for cfg in all_eval_configs if error_localizer_enabled(cfg)
            ]
            if el_enabled_config_ids and paginated_calls:
                page_detail_context["error_localizer_state_by_call"] = (
                    get_error_localizer_state_by_eval_config_for_calls(
                        [ce.id for ce in paginated_calls],
                        el_enabled_config_ids,
                        workspace=None,
                    )
                )

            # Whether each row's run keeps recordings, asked once for the
            # page, not once per row. Where that cannot be answered, the page
            # is not served.
            recordings_memo = _recording_verdict(prime_recordings_kept, paginated_calls)

            # Serialize the paginated call executions with new structure
            # Pass eval_configs and scenarios as context for the serializer
            call_executions_serializer = CallExecutionDetailSerializer(
                paginated_calls,
                many=True,
                context={
                    # Includes removed configs, so the serializer's own marker
                    # stamps their verdicts instead of dropping the rows.
                    # Deliberately no ``mark_removed_only``: this surface
                    # already resolves ``template_type``, the config-name
                    # fallback and the error-localizer flag for live evals.
                    "eval_configs": all_eval_configs_map,
                    "visible_eval_template_ids": visible_template_ids,
                    "scenarios": scenarios_map,
                    **page_detail_context,
                    "detail_mode": False,
                    RECORDINGS_KEPT_CONTEXT_KEY: recordings_memo,
                },
            )
            call_rows = call_executions_serializer.data
            for call, call_row in zip(paginated_calls or [], call_rows, strict=True):
                if not call_recordings_kept(call, recordings_memo):
                    # The call's own recordings, those of its provider data
                    # and metadata included, are left out of the row under
                    # any key too.
                    _withhold_row_recordings(call_row, call)

            # Get paginated response with proper structure
            paginated_response = paginator.get_paginated_response(call_rows)

            # Add column order and metadata to response. An evaluation column
            # survives while its config still exists, removed or not, or while
            # a harness row carries it; one whose config is gone entirely is
            # dropped, since column_order is persisted and pruned nowhere else.
            response_data = paginated_response.data
            response_data["column_order"] = [
                col
                for col in column_order
                if col.get("type") != "evaluation"
                or str(col.get("id")) in all_eval_configs_map
                or str(col.get("id")) in harness_eval_outputs
            ]
            response_data["error_messages"] = error_messages
            response_data["status"] = test_execution.status
            response_data["provider"] = (
                execution_agent_provider(test_execution)
                if test_execution.agent_definition_id or test_execution.agent_version_id
                else "prompt"
            )
            response_data["agent_type"] = agent_type

            return Response(response_data, status=status.HTTP_200_OK)

        except Http404:
            return _gm.not_found("Test execution not found")
        except RecordingVerdictUnavailable:
            return _recording_verdict_unavailable_response()
        except Exception as e:
            traceback.print_exc()
            return _gm.internal_server_error_response(
                f"Failed to retrieve test execution: {str(e)}"
            )


class PerformanceSummaryView(APIView):
    """
    API View to retrieve performance summary data for a specific test execution
    Focuses on Test Run Performance Metrics and Top Performing Scenarios

    Endpoint: GET /simulate/test-executions/{test_execution_id}/performance-summary/

    Response Format:
    {
        "test_run_performance_metrics": {
            "pass_rate": 80.0,
            "total_test_runs": 45,
            "latest_fail_rate": 8.0
        },
        "top_performing_scenarios": [
            {
                "scenario_name": "Password Reset",
                "test_count": 15,
                "performance_score": 8.9
            },
            {
                "scenario_name": "Product Inquiry",
                "test_count": 12,
                "performance_score": 8.2
            }
        ]
    }
    """

    permission_classes = [IsAuthenticated]

    @swagger_auto_schema(
        responses={
            200: PerformanceSummarySerializer,
            404: ErrorResponseSerializer,
            500: ErrorResponseSerializer,
        },
    )
    def get(self, request, test_execution_id, *args, **kwargs):
        """
        Get performance summary data for a specific test execution
        Returns:
        - Test Run Performance Metrics (Pass Rate, Total Test Runs, Latest Fail Rate)
        - Top Performing Scenarios with their performance scores
        """
        try:
            # Get the organization of the logged-in user
            user_organization = request_organization(request)

            if not user_organization:
                return _gm.not_found("Organization not found for the user.")

            # Get the test execution
            test_execution = get_object_or_404(
                TestExecution,
                run_test_workspace_filter(request, "run_test"),
                id=test_execution_id,
                run_test__organization=user_organization,
                run_test__deleted=False,
            )

            # Get all call executions for this test execution
            call_executions = CallExecution.objects.filter(
                test_execution=test_execution
            ).select_related("scenario", "test_execution")

            # Calculate Test Run Performance Metrics in a single query
            from django.db.models import Count, Q

            stats = call_executions.aggregate(
                total=Count("id"),
                failed=Count("id", filter=Q(status="failed")),
            )
            total_test_runs = stats["total"]
            failed_calls = stats["failed"]

            # Passed over scored calls, as the run page, the runs list and v3
            # analytics read it; 0 when no call was scored (the metrics
            # serializer takes no null).
            _, _, graded, _ = run_verdict_summaries([test_execution])
            graded_pass_rate: float | None = graded[test_execution.id][
                "graded_pass_rate"
            ]
            pass_rate = graded_pass_rate if graded_pass_rate is not None else 0

            # Calculate latest fail rate (failed calls / total calls)
            latest_fail_rate = (
                round((failed_calls / total_test_runs * 100), 1)
                if total_test_runs > 0
                else 0
            )

            # Calculate scenario performance scores
            scenario_performance = {}

            for call_execution in call_executions:
                scenario_id = str(call_execution.scenario.id)
                scenario_name = call_execution.scenario.name

                if scenario_id not in scenario_performance:
                    scenario_performance[scenario_id] = {
                        "name": scenario_name,
                        "test_count": 0,
                        "total_score": 0,
                        "scores": [],
                    }

                scenario_performance[scenario_id]["test_count"] += 1

                # Get overall score if available
                if call_execution.overall_score is not None:
                    scenario_performance[scenario_id]["total_score"] += (
                        call_execution.overall_score
                    )
                    scenario_performance[scenario_id]["scores"].append(
                        call_execution.overall_score
                    )

            # Calculate average scores for each scenario
            top_performing_scenarios = []
            for _scenario_id, data in scenario_performance.items():
                if data["scores"]:
                    avg_score = data["total_score"] / len(data["scores"])
                    top_performing_scenarios.append(
                        {
                            "scenario_name": data["name"],
                            "test_count": data["test_count"],
                            "performance_score": round(avg_score, 1),
                        }
                    )
                else:
                    # If no scores available, use a default score of 0
                    top_performing_scenarios.append(
                        {
                            "scenario_name": data["name"],
                            "test_count": data["test_count"],
                            "performance_score": 0.0,
                        }
                    )

            # Sort scenarios by performance score (highest first)
            top_performing_scenarios.sort(
                key=lambda x: x["performance_score"], reverse=True
            )

            # Limit to top 4 scenarios (as shown in the image)
            top_performing_scenarios = top_performing_scenarios[:4]

            # Prepare response data
            response_data = {
                "test_run_performance_metrics": {
                    "pass_rate": pass_rate,
                    "total_test_runs": total_test_runs,
                    "latest_fail_rate": latest_fail_rate,
                },
                "top_performing_scenarios": top_performing_scenarios,
            }

            # Validate and serialize the response data
            serializer = PerformanceSummarySerializer(data=response_data)
            serializer.is_valid(raise_exception=True)

            return Response(serializer.data, status=status.HTTP_200_OK)

        except Http404:
            return _gm.not_found("Test execution not found.")
        except Exception as e:
            traceback.print_exc()
            return _gm.internal_server_error_response(
                f"Failed to retrieve performance summary: {str(e)}"
            )


class TestExecutionAnalyticsView(APIView):
    """
    API View to retrieve analytics data for a specific test execution
    Provides data for charts including fail rate over test runs and evaluation categories over test runs

    Endpoint: GET /simulate/test-executions/{test_execution_id}/analytics/

    Response Format:
    {
        "fail_rate_over_test_runs": {
            "title": "Fail Rate Over Test Runs",
            "data": [
                {"test_run": 1, "fail_rate": 25.0, "total_calls": 10, "failed_calls": 2},
                {"test_run": 2, "fail_rate": 15.0, "total_calls": 10, "failed_calls": 1}
            ],
            "x_axis_label": "Test Runs",
            "y_axis_label": "Fail Rate (%)",
            "chart_type": "scatter"
        },
        "evaluation_categories_over_test_runs": {
            "title": "Evaluation Categories Over Test Runs",
            "data": [
                {"test_run": 1, "score_percentage": 85.0, "total_calls": 10, "scored_calls": 8},
                {"test_run": 2, "score_percentage": 90.0, "total_calls": 10, "scored_calls": 9}
            ],
            "x_axis_label": "Test Runs",
            "y_axis_label": "Score (%)",
            "chart_type": "line"
        },
        "metadata": {
            "total_test_runs": 15,
            "total_calls": 150,
            "test_execution_id": "uuid",
            "test_execution_name": "Test Name"
        }
    }
    """

    permission_classes = [IsAuthenticated]

    @swagger_auto_schema(
        responses={
            200: TestExecutionAnalyticsSerializer,
            404: ErrorResponseSerializer,
            500: ErrorResponseSerializer,
        },
    )
    def get(self, request, test_execution_id, *args, **kwargs):
        """
        Get analytics data for a specific test execution
        Returns:
        - Fail Rate Over Test Runs (scatter plot data)
        - Evaluation Categories Over Test Runs (line graph data)
        """
        try:
            # Get the organization of the logged-in user
            user_organization = request_organization(request)

            if not user_organization:
                return _gm.not_found("Organization not found for the user.")

            # Get the test execution
            test_execution = get_object_or_404(
                TestExecution,
                run_test_workspace_filter(request, "run_test"),
                id=test_execution_id,
                run_test__organization=user_organization,
                run_test__deleted=False,
            )

            # Get all call executions for this test execution, ordered by creation time
            call_executions = (
                CallExecution.objects.filter(test_execution=test_execution)
                .select_related("scenario", "test_execution")
                .order_by("created_at")
            )

            # Calculate Fail Rate Over Test Runs
            fail_rate_data = []
            total_calls = call_executions.count()

            if total_calls > 0:
                # Group calls by batches to simulate test runs
                # For simplicity, we'll create batches of calls and calculate fail rate for each batch
                batch_size = max(1, total_calls // 15)  # Create up to 15 data points
                current_batch = []
                test_run_number = 1

                for call_execution in call_executions:
                    current_batch.append(call_execution)

                    if len(current_batch) >= batch_size and test_run_number <= 15:
                        # Calculate fail rate for this batch
                        batch_total = len(current_batch)
                        batch_failed = sum(
                            1 for call in current_batch if call.status == "failed"
                        )
                        fail_rate = (
                            round((batch_failed / batch_total * 100), 1)
                            if batch_total > 0
                            else 0
                        )

                        fail_rate_data.append(
                            {
                                "test_run": test_run_number,
                                "fail_rate": fail_rate,
                                "total_calls": batch_total,
                                "failed_calls": batch_failed,
                            }
                        )

                        current_batch = []
                        test_run_number += 1

                # Handle remaining calls in the last batch
                if current_batch and test_run_number <= 15:
                    batch_total = len(current_batch)
                    batch_failed = sum(
                        1 for call in current_batch if call.status == "failed"
                    )
                    fail_rate = (
                        round((batch_failed / batch_total * 100), 1)
                        if batch_total > 0
                        else 0
                    )

                    fail_rate_data.append(
                        {
                            "test_run": test_run_number,
                            "fail_rate": fail_rate,
                            "total_calls": batch_total,
                            "failed_calls": batch_failed,
                        }
                    )

            # Calculate Evaluation Categories Over Test Runs
            evaluation_data = []

            if total_calls > 0:
                # Use the same batching logic for evaluation scores
                current_batch = []
                test_run_number = 1

                for call_execution in call_executions:
                    current_batch.append(call_execution)

                    if len(current_batch) >= batch_size and test_run_number <= 15:
                        # Calculate average score for this batch
                        valid_scores = [
                            call.overall_score
                            for call in current_batch
                            if call.overall_score is not None
                        ]

                        if valid_scores:
                            avg_score = sum(valid_scores) / len(valid_scores)
                            # Convert to percentage (assuming scores are 0-1, convert to 0-100)
                            score_percentage = round(avg_score * 100, 1)
                        else:
                            score_percentage = 0.0

                        evaluation_data.append(
                            {
                                "test_run": test_run_number,
                                "score_percentage": score_percentage,
                                "total_calls": len(current_batch),
                                "scored_calls": len(valid_scores),
                            }
                        )

                        current_batch = []
                        test_run_number += 1

                # Handle remaining calls in the last batch
                if current_batch and test_run_number <= 15:
                    valid_scores = [
                        call.overall_score
                        for call in current_batch
                        if call.overall_score is not None
                    ]

                    if valid_scores:
                        avg_score = sum(valid_scores) / len(valid_scores)
                        score_percentage = round(avg_score * 100, 1)
                    else:
                        score_percentage = 0.0

                    evaluation_data.append(
                        {
                            "test_run": test_run_number,
                            "score_percentage": score_percentage,
                            "total_calls": len(current_batch),
                            "scored_calls": len(valid_scores),
                        }
                    )

            # Prepare response data
            response_data = {
                "fail_rate_over_test_runs": {
                    "title": "Fail Rate Over Test Runs",
                    "data": fail_rate_data,
                    "x_axis_label": "Test Runs",
                    "y_axis_label": "Fail Rate (%)",
                    "chart_type": "scatter",
                },
                "evaluation_categories_over_test_runs": {
                    "title": "Evaluation Categories Over Test Runs",
                    "data": evaluation_data,
                    "x_axis_label": "Test Runs",
                    "y_axis_label": "Score (%)",
                    "chart_type": "line",
                },
                "metadata": {
                    "total_test_runs": len(fail_rate_data),
                    "total_calls": total_calls,
                    "test_execution_id": str(test_execution.id),
                    "test_execution_name": test_execution.run_test.name,
                },
            }

            # Validate and serialize the response data
            serializer = TestExecutionAnalyticsSerializer(data=response_data)
            serializer.is_valid(raise_exception=True)

            return Response(serializer.data, status=status.HTTP_200_OK)

        except Http404:
            return _gm.not_found("Test execution not found.")
        except Exception as e:
            traceback.print_exc()
            return _gm.internal_server_error_response(
                f"Failed to retrieve analytics data: {str(e)}"
            )


class RunTestAnalyticsView(APIView):
    """
    API View to retrieve analytics data for a specific run test across multiple test executions
    Provides aggregated analytics data for comparison across different test runs

    Endpoint: GET /simulate/run-tests/{run_test_id}/analytics/

    Response Format:
    {
        "run_test_info": {
            "id": "uuid",
            "name": "Test Name",
            "description": "Test Description",
            "total_test_executions": 5,
            "total_calls": 150
        },
        "fail_rate_trends": [
            {
                "test_execution_id": "uuid",
                "test_execution_name": "Execution 2024-01-15 10:30",
                "created_at": "2024-01-15T10:30:00Z",
                "fail_rate": 15.0,
                "total_calls": 30,
                "failed_calls": 4
            }
        ],
        "evaluation_score_trends": [
            {
                "test_execution_id": "uuid",
                "test_execution_name": "Execution 2024-01-15 10:30",
                "created_at": "2024-01-15T10:30:00Z",
                "score_percentage": 85.0,
                "total_calls": 30,
                "scored_calls": 25
            }
        ],
        "performance_comparison": [
            {
                "test_execution_id": "uuid",
                "test_execution_name": "Execution 2024-01-15 10:30",
                "created_at": "2024-01-15T10:30:00Z",
                "status": "completed",
                "total_calls": 30,
                "completed_calls": 26,
                "failed_calls": 4,
                "success_rate": 86.7,
                "fail_rate": 13.3,
                "avg_score": 85.0,
                "duration_seconds": 180
            }
        ],
        "summary_stats": {
            "avg_success_rate": 85.0,
            "avg_fail_rate": 15.0,
            "avg_evaluation_score": 87.5,
            "total_executions": 5,
            "best_success_rate": 95.0,
            "worst_success_rate": 75.0,
            "best_evaluation_score": 92.0,
            "worst_evaluation_score": 80.0
        }
    }
    """

    permission_classes = [IsAuthenticated]

    @swagger_auto_schema(
        responses={
            200: RunTestAnalyticsSerializer,
            404: ErrorResponseSerializer,
            500: ErrorResponseSerializer,
        },
    )
    def get(self, request, run_test_id, *args, **kwargs):
        """
        Get analytics data for a specific run test across multiple test executions
        Returns:
        - Aggregated fail rate trends
        - Aggregated evaluation score trends
        - Performance comparison across test executions
        """
        try:
            # Get the organization of the logged-in user
            user_organization = request_organization(request)

            if not user_organization:
                return _gm.not_found("Organization not found for the user.")

            # Get the run test
            run_test = get_object_or_404(
                _readable_run_tests(request, user_organization),
                id=run_test_id,
            )

            # Get all test executions for this run test, ordered by creation time
            test_executions = (
                user_executions().filter(run_test=run_test).order_by("created_at")
            )

            # Get all call executions for all test executions
            call_executions = (
                CallExecution.objects.filter(test_execution__in=test_executions)
                .select_related("test_execution", "scenario")
                .order_by("created_at")
            )

            # Calculate aggregated analytics data
            analytics_data = {
                "run_test_info": {
                    "id": str(run_test.id),
                    "name": run_test.name,
                    "description": run_test.description,
                    "total_test_executions": test_executions.count(),
                    "total_calls": call_executions.count(),
                },
                "fail_rate_trends": [],
                "evaluation_score_trends": [],
                "performance_comparison": [],
            }

            # Calculate trends across test executions
            for test_execution in test_executions:
                execution_calls = call_executions.filter(test_execution=test_execution)
                total_calls = execution_calls.count()

                if total_calls > 0:
                    # Calculate fail rate for this test execution
                    failed_calls = execution_calls.filter(status="failed").count()
                    fail_rate = round((failed_calls / total_calls * 100), 1)

                    # Calculate average evaluation score for this test execution
                    valid_scores = [
                        call.overall_score
                        for call in execution_calls
                        if call.overall_score is not None
                    ]
                    avg_score = 0.0
                    if valid_scores:
                        avg_score = sum(valid_scores) / len(valid_scores)
                        avg_score_percentage = round(avg_score * 100, 1)
                    else:
                        avg_score_percentage = 0.0

                    # Add to trends
                    analytics_data["fail_rate_trends"].append(
                        {
                            "test_execution_id": str(test_execution.id),
                            "test_execution_name": f"Execution {test_execution.created_at.strftime('%Y-%m-%d %H:%M')}",
                            "created_at": test_execution.created_at.isoformat(),
                            "fail_rate": fail_rate,
                            "total_calls": total_calls,
                            "failed_calls": failed_calls,
                        }
                    )

                    analytics_data["evaluation_score_trends"].append(
                        {
                            "test_execution_id": str(test_execution.id),
                            "test_execution_name": f"Execution {test_execution.created_at.strftime('%Y-%m-%d %H:%M')}",
                            "created_at": test_execution.created_at.isoformat(),
                            "score_percentage": avg_score_percentage,
                            "total_calls": total_calls,
                            "scored_calls": len(valid_scores),
                        }
                    )

                    # Performance comparison data
                    analytics_data["performance_comparison"].append(
                        {
                            "test_execution_id": str(test_execution.id),
                            "test_execution_name": f"Execution {test_execution.created_at.strftime('%Y-%m-%d %H:%M')}",
                            "created_at": test_execution.created_at.isoformat(),
                            "status": test_execution.status,
                            "total_calls": total_calls,
                            "completed_calls": test_execution.completed_calls,
                            "failed_calls": test_execution.failed_calls,
                            "success_rate": test_execution.success_rate,
                            "fail_rate": fail_rate,
                            "avg_score": avg_score_percentage,
                            "duration_seconds": test_execution.duration_seconds,
                        }
                    )

            # Sort trends by creation date
            analytics_data["fail_rate_trends"].sort(key=lambda x: x["created_at"])
            analytics_data["evaluation_score_trends"].sort(
                key=lambda x: x["created_at"]
            )
            analytics_data["performance_comparison"].sort(key=lambda x: x["created_at"])

            # Add summary statistics
            if analytics_data["performance_comparison"]:
                success_rates = [
                    p["success_rate"] for p in analytics_data["performance_comparison"]
                ]
                fail_rates = [
                    p["fail_rate"] for p in analytics_data["performance_comparison"]
                ]
                avg_scores = [
                    p["avg_score"] for p in analytics_data["performance_comparison"]
                ]

                analytics_data["summary_stats"] = {
                    "avg_success_rate": round(
                        sum(success_rates) / len(success_rates), 1
                    ),
                    "avg_fail_rate": round(sum(fail_rates) / len(fail_rates), 1),
                    "avg_evaluation_score": round(sum(avg_scores) / len(avg_scores), 1),
                    "total_executions": len(analytics_data["performance_comparison"]),
                    "best_success_rate": max(success_rates),
                    "worst_success_rate": min(success_rates),
                    "best_evaluation_score": max(avg_scores),
                    "worst_evaluation_score": min(avg_scores),
                }

            return Response(analytics_data, status=status.HTTP_200_OK)

        except Http404:
            return _gm.not_found("Run test not found.")
        except Exception as e:
            traceback.print_exc()
            return _gm.internal_server_error_response(
                f"Failed to retrieve run test analytics: {str(e)}"
            )


class CallExecutionDetailView(APIView):
    """
    API View to retrieve a specific call execution with all its details
    """

    permission_classes = [IsAuthenticated]

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.gm = GeneralMethods()

    @swagger_auto_schema(
        responses={
            200: CallExecutionDetailSerializer,
            404: CallExecutionErrorResponseSerializer,
            500: CallExecutionErrorResponseSerializer,
        },
    )
    def get(self, request, call_execution_id, *args, **kwargs):
        """Get a specific call execution with all its details"""
        try:
            # Get the organization of the logged-in user
            user_organization = request_organization(request)

            if not user_organization:
                return self.gm.not_found("Organization not found for the user.")

            # Get the call execution
            call_execution = get_object_or_404(
                CallExecution,
                run_test_workspace_filter(request, "test_execution__run_test"),
                id=call_execution_id,
                test_execution__run_test__organization=user_organization,
                test_execution__run_test__deleted=False,
            )

            # Mirror the list endpoint's lookup so the drawer's
            # "Compare with baseline" button stays visible after the
            # detail fetch.
            row_session_id_map = {}
            row_id = call_execution.row_id
            if not row_id and isinstance(call_execution.call_metadata, dict):
                row_id = call_execution.call_metadata.get("row_id")
            if row_id:
                metadata = (
                    Row.all_objects.filter(id=row_id)
                    .values_list("metadata", flat=True)
                    .first()
                )
                scenario_ids = call_execution.test_execution.scenario_ids
                is_replay = (
                    bool(scenario_ids)
                    and Scenarios.objects.filter(
                        id__in=scenario_ids,
                        deleted=False,
                        metadata__created_from="replay_session",
                    ).exists()
                )
                baseline_id = resolve_baseline_id(metadata, is_replay=is_replay)
                if baseline_id:
                    row_session_id_map[str(row_id)] = baseline_id

            # Whether the call's run keeps recordings, asked before anything is
            # served. Where that cannot be answered, the call is not served.
            recordings_memo: dict = {}
            keeps_recordings = _recording_verdict(
                call_recordings_kept, call_execution, recordings_memo
            )

            # Serialize with the same serializer as the list view, but with full detail
            serializer = CallExecutionDetailSerializer(
                call_execution,
                context={
                    "request": request,
                    "eval_configs": build_eval_configs_map(call_execution),
                    "scenarios": {},
                    "row_session_id_map": row_session_id_map,
                    "rows_map": {},
                    "columns_by_dataset": {},
                    "cells_by_row": {},
                    "snapshots_by_call": {},
                    "detail_mode": True,
                    RECORDINGS_KEPT_CONTEXT_KEY: recordings_memo,
                },
            )

            # Attach trace_details (trace_id, parent_span_id, attributes,
            # simulated_sessions) so the voice drawer's Attributes tab has
            # data to render. The serializer itself can't populate this
            # without an extra ObservationSpan query per instance, so we
            # add it here in the detail view where a one-row lookup is cheap.
            response_data = dict(serializer.data)
            # add_trace_details_to_call_executions([response_data])

            # Shape parity with the observe drawer: when a trace is linked,
            # also return the full serialized observation spans array. The
            # voice drawer's unified data path (`data.observation_span`)
            # then works the same in simulate and observe modes — same
            # Attributes tab code path, same Logs code path. If no linkage
            # exists (e.g. older tests whose spans were never ingested),
            # this stays absent and the drawer falls back to
            # `trace_details.attributes` as before.
            trace_id = (response_data.get("trace_details") or {}).get("trace_id")
            if trace_id:
                from tracer.serializers.observation_span import (
                    ObservationSpanSerializer,
                )

                trace = (
                    Trace.objects.filter(id=trace_id)
                    .prefetch_related("observation_spans")
                    .first()
                )
                if trace:
                    response_data["observation_span"] = [
                        ObservationSpanSerializer(span).data
                        for span in trace.observation_spans.all()
                    ]

            # Observability-off calls have no ObservationSpan but we still
            # hold the full provider payload on `provider_call_data`. We
            # reuse the same flattener the ingest pipeline runs for
            # observability-on calls (`_extract_eval_attributes`) so the
            # drawer's Attributes tab sees the exact same shape — flat
            # keys like `raw_log`, `vapi.call_id`, `call.duration`,
            # `cost_breakdown.*`, `gen_ai.*` — instead of a single
            # collapsed raw_log tree. `include_call_logs=False` skips the
            # blocking GET against `artifact.logUrl`; CallExecutionLogsView
            # handles that asynchronously via the ingest task.
            pcd = public_provider_call_data(call_execution.provider_call_data or {})
            vapi_data = pcd.get("vapi") if isinstance(pcd.get("vapi"), dict) else None
            if vapi_data:
                from tracer.utils.vapi import _extract_eval_attributes

                response_data["attributes"] = _extract_eval_attributes(
                    vapi_data, include_call_logs=False
                )
            else:
                # Other providers (Bland, Retell, ElevenLabs, Twilio): reuse the
                # same per-provider normalizer the ingest pipeline runs, so the
                # Attributes tab renders flat eval attributes (call.duration,
                # conversation.transcript.*, cost, ...) instead of a single
                # collapsed raw_log tree. Falls back to raw_log if no normalizer
                # matches the provider key.
                from tracer.utils.observability_provider import (
                    flatten_provider_call_attributes,
                )

                provider_key, provider_data = next(
                    ((k, v) for k, v in pcd.items() if isinstance(v, dict)),
                    (None, None),
                )
                if provider_data:
                    attrs = flatten_provider_call_attributes(
                        provider_key, provider_data
                    )
                    response_data["attributes"] = attrs or {"raw_log": provider_data}

            # The serializer already withheld the call's own recordings; the
            # provider attributes and spans added above are held to the same
            # rule where the run keeps no recordings, the call's own recording
            # URLs under any other key included.
            if not keeps_recordings:
                withhold_call_recordings(
                    response_data, call_recording_source(call_execution)
                )
                # The provider attributes serve no URL at all, whichever
                # normalizer built them and in the raw provider payload
                # alike, so a recording under a key that names none, in any
                # spelling, is left out with the rest.
                if "attributes" in response_data:
                    response_data["attributes"] = without_urls(
                        response_data["attributes"]
                    )

            return Response(response_data, status=status.HTTP_200_OK)

        except Http404:
            return self.gm.not_found("Call execution not found")
        except RecordingVerdictUnavailable:
            return _recording_verdict_unavailable_response()
        except Exception as e:
            logger.exception(
                "error_retrieving_call_execution",
                call_execution_id=str(call_execution_id),
                error=str(e),
            )
            return self.gm.internal_server_error_response(
                f"Failed to retrieve call execution: {str(e)}"
            )

    # used only for marking call completed, failed, or cancelled.
    @validated_request(
        request_serializer=CallExecutionStatusUpdateSerializer,
        responses={
            200: CallExecutionSerializer,
            400: CallExecutionErrorResponseSerializer,
            404: CallExecutionErrorResponseSerializer,
            500: CallExecutionErrorResponseSerializer,
        },
        reject_unknown_fields=True,
    )
    def patch(self, request, call_execution_id, *args, **kwargs):
        """Update the status of a specific call execution"""
        try:
            from simulate.services.alk_simulate_ingestion import (
                FINISHED_CALL_WRITE_REFUSAL,
                is_terminal_call,
            )
            from simulate.views.chat_simulation import exclude_platform_owned_calls

            # Get the organization of the logged-in user
            user_organization = request_organization(request)

            if not user_organization:
                return self.gm.bad_request("Organization not found for the user")

            is_internal_runner = getattr(request.user, "is_internal_service", False)
            new_status = request.validated_data["status"]
            caller_settable_statuses = (
                CallExecution.CallStatus.COMPLETED,
                CallExecution.CallStatus.FAILED,
                CallExecution.CallStatus.CANCELLED,
            )
            if not is_internal_runner and new_status not in caller_settable_statuses:
                return self.gm.bad_request(
                    "Status must be one of completed, failed, or cancelled"
                )

            # Get the call execution
            calls_qs = (
                CallExecution.objects.all()
                if is_internal_runner
                else exclude_platform_owned_calls(CallExecution.objects.all())
            )
            get_object_or_404(
                calls_qs,
                run_test_workspace_filter(request, "test_execution__run_test"),
                id=call_execution_id,
                deleted=False,
                test_execution__run_test__organization=user_organization,
                test_execution__run_test__deleted=False,
            )

            # Do NOT persist raw error details from the client into DB.
            # Use a safe generic reason instead (prevents leaking internal errors/stacktraces).
            generic_failure_reason = "Error processing simulation"
            ended_reason = request.validated_data.get("ended_reason")

            # Update status atomically. Only the call row is locked, so a status
            # update never waits on work holding its run or execution rows.
            with transaction.atomic():
                locked_qs = CallExecution.objects.select_for_update(of=("self",))
                if not is_internal_runner:
                    locked_qs = exclude_platform_owned_calls(locked_qs)
                call_execution_locked = locked_qs.filter(
                    id=call_execution_id,
                    deleted=False,
                    test_execution__run_test__organization=user_organization,
                    test_execution__run_test__deleted=False,
                ).first()
                if call_execution_locked is None:
                    return self.gm.not_found("Call execution not found")
                if not is_internal_runner and is_terminal_call(call_execution_locked):
                    return self.gm.custom_error_response(
                        409, FINISHED_CALL_WRITE_REFUSAL
                    )

                old_status = call_execution_locked.status
                call_execution_locked.status = new_status

                # Update timestamps based on status
                now = timezone.now()
                if new_status in [
                    CallExecution.CallStatus.FAILED,
                    CallExecution.CallStatus.CANCELLED,
                ]:
                    if not call_execution_locked.ended_at:
                        call_execution_locked.ended_at = now

                # Only store a generic reason (never raw error text from request).
                if new_status == CallExecution.CallStatus.FAILED:
                    call_execution_locked.ended_reason = generic_failure_reason
                    ended_reason = generic_failure_reason
                elif (
                    new_status == CallExecution.CallStatus.CANCELLED
                    and ended_reason is not None
                ):
                    # For cancellations, keep existing behavior (optional reason), but avoid accidental leakage.
                    call_execution_locked.ended_reason = str(ended_reason)[:200]
                    ended_reason = call_execution_locked.ended_reason
                elif (
                    new_status == CallExecution.CallStatus.COMPLETED
                    and ended_reason is not None
                ):
                    # For completed with error (partial completion), store the error reason
                    # This happens when a chat had some successful turns before failing
                    call_execution_locked.ended_reason = str(ended_reason)[:200]
                    ended_reason = call_execution_locked.ended_reason

                # Save the updated call execution
                update_fields = ["status", "updated_at"]
                if new_status in [
                    CallExecution.CallStatus.FAILED,
                    CallExecution.CallStatus.CANCELLED,
                    CallExecution.CallStatus.COMPLETED,
                ]:
                    if not call_execution_locked.ended_at:
                        call_execution_locked.ended_at = now
                    update_fields.append("ended_at")
                if ended_reason is not None:
                    update_fields.append("ended_reason")

                call_execution_locked.save(update_fields=update_fields)

                logger.info(
                    "call_execution_status_updated",
                    call_execution_id=str(call_execution_locked.id),
                    old_status=old_status,
                    new_status=new_status,
                    ended_reason=ended_reason,
                )

            # Serialize and return the updated call execution. Only the
            # response reads whether the call's run keeps recordings; where
            # that cannot be answered, the call is not served.
            recordings_memo = _recording_verdict(
                prime_recordings_kept, [call_execution_locked]
            )
            serializer = CallExecutionSerializer(
                call_execution_locked,
                context={
                    "request": request,
                    RECORDINGS_KEPT_CONTEXT_KEY: recordings_memo,
                },
            )

            return Response(serializer.data, status=status.HTTP_200_OK)

        except Http404:
            return self.gm.not_found("Call execution not found")
        except CallExecution.DoesNotExist:
            return self.gm.not_found("Call execution not found")
        except RecordingVerdictUnavailable:
            return _recording_verdict_unavailable_response()
        except Exception as e:
            logger.exception(
                "error_updating_call_execution_status",
                call_execution_id=str(call_execution_id),
                error=str(e),
            )
            return self.gm.internal_server_error_response(
                "Failed to update call execution status"
            )


class CallExecutionLogsView(APIView):
    """
    Paginated API to retrieve stored log entries for a call execution.
    """

    permission_classes = [IsAuthenticated]

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.gm = GeneralMethods()
        self.pagination_class = ExtendedPageNumberPagination()

    @swagger_auto_schema(
        responses={
            200: CallExecutionLogsResponseSerializer,
            404: CallExecutionErrorResponseSerializer,
            500: CallExecutionErrorResponseSerializer,
        },
    )
    def get(self, request, call_execution_id, *args, **kwargs):
        try:
            user_organization = request_organization(request)
            if not user_organization:
                return self.gm.bad_request("Organization not found for the user.")
            customer_call_id = request.query_params.get(
                "customer_call_id"
            ) or request.query_params.get("vapi_call_id")
            call_execution_filters = {
                "test_execution__run_test__organization": user_organization,
                "test_execution__run_test__deleted": False,
            }
            if customer_call_id:
                call_execution = CallExecution.objects.filter(
                    run_test_workspace_filter(request, "test_execution__run_test"),
                    customer_call_id=customer_call_id,
                    **call_execution_filters,
                ).first()
                if not call_execution:
                    return self.gm.not_found("Call execution not found.")
            else:
                call_execution = get_object_or_404(
                    CallExecution,
                    run_test_workspace_filter(request, "test_execution__run_test"),
                    id=call_execution_id,
                    **call_execution_filters,
                )

            source = CallLogEntry.LogSource.CUSTOMER

            base_queryset = CallLogEntry.objects.filter(
                call_execution=call_execution, source=source
            )
            queryset = base_queryset

            severity_text = request.query_params.get("severity_text")
            if severity_text is not None:
                try:
                    queryset = queryset.filter(severity_text=severity_text)
                except (TypeError, ValueError):
                    pass

            category = request.query_params.get("category")
            if category:
                queryset = queryset.filter(category__iexact=category)

            search_term = request.query_params.get("search")
            if search_term:
                queryset = queryset.filter(payload__icontains=search_term)

            queryset = queryset.order_by("logged_at", "created_at")

            # Lazy backfill: observability-off simulate calls never had their
            # artifact log file downloaded at ingest time, but the URL is
            # sitting on `provider_call_data.vapi.artifact.logUrl`. First
            # Logs-tab open triggers the existing ingest task; the response
            # marks ingestion as pending so the frontend can poll until rows
            # exist or the task records an empty summary.
            has_stored_logs = base_queryset.exists()
            pcd = call_execution.provider_call_data or {}
            vapi = pcd.get("vapi") if isinstance(pcd, dict) else None
            retell = pcd.get("retell") if isinstance(pcd, dict) else None
            vapi_log_url = (
                (vapi.get("artifact") or {}).get("logUrl")
                if isinstance(vapi, dict)
                else None
            )
            retell_log_url = (
                retell.get("public_log_url") if isinstance(retell, dict) else None
            )
            # A Retell agent's own log is Retell's public log; the Vapi entry
            # in the same call data belongs to the platform's side of the call.
            execution = call_execution.test_execution
            agent_version = execution.agent_version or call_execution.agent_version
            agent_snapshot = getattr(agent_version, "configuration_snapshot", None)
            agent_provider = (
                agent_snapshot.get("provider")
                if isinstance(agent_snapshot, dict)
                else None
            ) or getattr(execution.agent_definition, "provider", None)
            agent_provider = str(agent_provider or "").strip().lower()
            prefer_retell = bool(retell_log_url) and (
                not vapi_log_url or agent_provider == "retell"
            )
            provider_log_url = retell_log_url if prefer_retell else vapi_log_url
            log_provider = "retell" if prefer_retell else "vapi"
            log_url = call_execution.customer_log_url or provider_log_url
            has_ingestion_summary = bool(call_execution.customer_logs_summary)
            should_start_ingestion = (
                not has_stored_logs
                and bool(log_url)
                and not has_ingestion_summary
                and call_execution.logs_ingested_at is None
            )

            if should_start_ingestion:
                dispatch_started_at = timezone.now()
                update_kwargs = {"logs_ingested_at": dispatch_started_at}
                if not call_execution.customer_log_url and provider_log_url:
                    update_kwargs["customer_log_url"] = provider_log_url

                claimed_ingestion = CallExecution.objects.filter(
                    id=call_execution.id,
                    logs_ingested_at__isnull=True,
                ).update(**update_kwargs)

                if claimed_ingestion:
                    call_execution.logs_ingested_at = dispatch_started_at
                    if "customer_log_url" in update_kwargs:
                        call_execution.customer_log_url = provider_log_url

                    try:
                        from ee.voice.tasks.call_log_tasks import ingest_call_logs_task
                    except ImportError:
                        empty_summary = _empty_call_log_summary(
                            "ee_voice_not_available"
                        )
                        CallExecution.objects.filter(
                            id=call_execution.id,
                            logs_ingested_at=dispatch_started_at,
                        ).update(customer_logs_summary=empty_summary)
                        call_execution.customer_logs_summary = empty_summary
                        logger.info(
                            "call_log_ingestion_task_unavailable",
                            call_execution_id=str(call_execution.id),
                        )
                    else:
                        # The task resolves the call-log key for the execution's
                        # version itself.
                        provider_call_id = (
                            retell.get("call_id")
                            if log_provider == "retell" and isinstance(retell, dict)
                            else (vapi.get("id") if isinstance(vapi, dict) else None)
                        )

                        try:
                            ingest_call_logs_task.apply_async(
                                args=(str(call_execution.id), log_url),
                                kwargs={
                                    "verify_ssl": False,
                                    "source": CallLogEntry.LogSource.CUSTOMER,
                                    "call_id": provider_call_id,
                                },
                            )
                        except Exception:
                            CallExecution.objects.filter(
                                id=call_execution.id,
                                logs_ingested_at=dispatch_started_at,
                            ).update(logs_ingested_at=None)
                            call_execution.logs_ingested_at = None
                            raise
                else:
                    call_execution.refresh_from_db(
                        fields=[
                            "customer_log_url",
                            "customer_logs_summary",
                            "logs_ingested_at",
                        ]
                    )

            has_ingestion_summary = bool(call_execution.customer_logs_summary)
            ingest_attempt_at = call_execution.logs_ingested_at
            recently_started_ingest = (
                ingest_attempt_at is None
                or timezone.now() - ingest_attempt_at < timedelta(minutes=5)
            )
            ingestion_pending = (
                not has_stored_logs
                and bool(log_url)
                and not has_ingestion_summary
                and recently_started_ingest
            )

            # Intentionally return a 200 with an empty page when no rows
            # match — the frontend Logs tab distinguishes "no logs yet /
            # ingestion pending" from real errors by the HTTP status.
            paginator = self.pagination_class
            paginated_entries = paginator.paginate_queryset(
                queryset, request, view=self
            )

            results = [
                {
                    "id": str(entry.id),
                    "logged_at": entry.logged_at.isoformat(),
                    "level": entry.level,
                    "severity_text": entry.severity_text,
                    "category": entry.category,
                    "body": entry.body,
                    "attributes": entry.attributes,
                    "payload": entry.payload,
                }
                for entry in paginated_entries
            ]

            active_summary = (
                call_execution.customer_logs_summary
                if source == CallLogEntry.LogSource.CUSTOMER
                else call_execution.logs_summary
            )
            ingestion_error = (
                active_summary.get("error")
                if isinstance(active_summary, dict)
                else None
            )
            logs_serializer = CallExecutionLogsResponseSerializer(
                {
                    "results": results,
                    "source": source,
                    "ingestion_pending": ingestion_pending,
                }
            )
            response_payload = dict(logs_serializer.data)
            if ingestion_error:
                response_payload["ingestion_error"] = str(ingestion_error)
            return paginator.get_paginated_response(response_payload)

        except Http404:
            return self.gm.not_found("Call execution not found.")
        except Exception as e:  # noqa: BLE001
            logger.exception("Failed to fetch call execution logs")
            return self.gm.internal_server_error_response(
                f"Failed to retrieve call execution logs: {str(e)}"
            )


class TestExecutionColumnOrderView(APIView):
    """
    API View to update column order for a test execution
    """

    permission_classes = [IsAuthenticated]

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.gm = GeneralMethods()

    @validated_request(
        request_serializer=TestExecutionColumnOrderSerializer,
        responses={
            200: TestExecutionColumnOrderResponseSerializer,
            400: ApiTextErrorResponseSerializer,
            404: ErrorResponseSerializer,
            500: ErrorResponseSerializer,
        },
        reject_unknown_fields=True,
    )
    def put(self, request, test_execution_id, *args, **kwargs):
        """Update column order for a test execution"""
        try:
            # Get the organization of the logged-in user
            user_organization = request_organization(request)

            if not user_organization:
                return self.gm.not_found("Organization not found for the user.")

            # Get the test execution
            test_execution = get_object_or_404(
                TestExecution,
                run_test_workspace_filter(request, "run_test"),
                id=test_execution_id,
                run_test__organization=user_organization,
                run_test__deleted=False,
            )

            # Update column order in execution_metadata
            if not isinstance(test_execution.execution_metadata, dict):
                test_execution.execution_metadata = {}
            column_order = request.validated_data["column_order"]
            _save_column_order(
                test_execution, column_order, mark_provider=True, touch_updated_at=True
            )

            return Response(
                {
                    "message": "Column order updated successfully",
                    "column_order": column_order,
                },
                status=status.HTTP_200_OK,
            )

        except Http404:
            return self.gm.not_found("Test execution not found")
        except Exception as e:
            return self.gm.internal_server_error_response(
                f"Failed to update column order: {str(e)}"
            )


class TestExecutionDeleteView(APIView):
    """
    API View to delete a specific test execution
    """

    permission_classes = [IsAuthenticated]

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.gm = GeneralMethods()

    @swagger_auto_schema(
        responses={
            400: ApiTextErrorResponseSerializer,
            404: ErrorResponseSerializer,
            500: ErrorResponseSerializer,
        }
    )
    def delete(self, request, test_execution_id, *args, **kwargs):
        """Delete a specific test execution"""
        try:
            # Get the organization of the logged-in user
            user_organization = request_organization(request)

            if not user_organization:
                return self.gm.not_found("Organization not found for the user.")

            # Get the test execution
            test_execution = get_object_or_404(
                user_executions(),
                run_test_workspace_filter(request, "run_test"),
                id=test_execution_id,
                run_test__organization=user_organization,
                run_test__deleted=False,
            )

            # Check if test execution is currently running
            if test_execution.status == TestExecution.ExecutionStatus.RUNNING:
                return self.gm.bad_request(
                    "Cannot delete a test execution that is currently running."
                )

            now = timezone.now()
            test_execution.calls.filter(deleted=False).update(
                deleted=True, deleted_at=now
            )
            test_execution.delete()

            return Response(
                {"message": "Test execution deleted successfully."},
                status=status.HTTP_200_OK,
            )

        except Http404:
            return self.gm.not_found("Test execution not found")
        except Exception as e:
            return self.gm.internal_server_error_response(
                f"Failed to delete test execution: {str(e)}"
            )


class TestExecutionBulkDeleteView(APIView):
    """
    API View to handle bulk test execution delete requests.
    Deletes multiple test executions within a run test.
    """

    permission_classes = [IsAuthenticated]

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self._gm = GeneralMethods()

    @validated_request(
        request_serializer=TestExecutionBulkDeleteSerializer,
        responses={
            200: TestExecutionBulkDeleteResponseSerializer,
            400: ApiTextErrorResponseSerializer,
            404: ErrorResponseSerializer,
            500: ErrorResponseSerializer,
        },
        reject_unknown_fields=True,
    )
    def post(self, request, run_test_id):
        """
        Delete multiple test executions within a run test.

        Args:
            run_test_id: UUID of the RunTest containing the test executions to delete
        """
        try:
            user_organization = request_organization(request)

            if not user_organization:
                return self._gm.not_found("Organization not found for the user.")

            run_test = get_object_or_404(
                RunTest,
                run_test_workspace_filter(request),
                id=run_test_id,
                organization=user_organization,
                deleted=False,
            )

            select_all = request.validated_data.get("select_all", False)
            test_execution_ids = request.validated_data.get("test_execution_ids", [])

            # Get test executions to delete
            if select_all:
                test_executions = user_executions().filter(run_test=run_test)
                if test_execution_ids:
                    test_executions = test_executions.exclude(id__in=test_execution_ids)
            else:
                test_executions = user_executions().filter(
                    id__in=test_execution_ids, run_test=run_test
                )

            if not test_executions.exists():
                return self._gm.bad_request(
                    "No test executions found that can be deleted."
                )

            # Check for active test executions (running, pending, or cancelling)
            non_deletable_statuses = [
                TestExecution.ExecutionStatus.RUNNING,
                TestExecution.ExecutionStatus.PENDING,
                TestExecution.ExecutionStatus.CANCELLING,
            ]
            active = test_executions.filter(status__in=non_deletable_statuses)
            if active.exists():
                active_ids = list(active.values_list("id", flat=True))
                return self._gm.bad_request(
                    f"Cannot delete test executions that are currently active. "
                    f"Active IDs: {[str(id) for id in active_ids]}"
                )

            from simulate.models import HostedHarnessJob

            finished = (
                HostedHarnessJob.State.COMPLETED,
                HostedHarnessJob.State.FAILED,
                HostedHarnessJob.State.CANCELED,
            )
            # An environment's run can still be winding down after its calls ended.
            # Deleted now, it would read as a run not begun yet once it finished.
            unfinished = test_executions.filter(
                hosted_harness_job__environment__isnull=False
            ).exclude(hosted_harness_job__state__in=finished)
            if unfinished.exists():
                unfinished_ids = list(unfinished.values_list("id", flat=True))
                return self._gm.bad_request(
                    f"Cannot delete test executions whose run is still finishing. "
                    f"Try again once it ends. "
                    f"Unfinished IDs: {[str(id) for id in unfinished_ids]}"
                )

            deleted_ids = [
                str(id) for id in test_executions.values_list("id", flat=True)
            ]
            count = len(deleted_ids)

            with transaction.atomic():
                now = timezone.now()
                # The delete leaves an environment's run without its execution, like
                # a run not begun yet; hide each finished one with it.
                HostedHarnessJob.no_workspace_objects.filter(
                    test_execution_id__in=deleted_ids,
                    environment__isnull=False,
                    state__in=finished,
                ).update(deleted=True, deleted_at=now)
                # Soft delete like the single delete: a queryset delete would
                # cascade away calls, receipts and investigations.
                CallExecution.objects.filter(
                    test_execution_id__in=deleted_ids, deleted=False
                ).update(deleted=True, deleted_at=now)
                TestExecution.objects.filter(id__in=deleted_ids).update(
                    deleted=True, deleted_at=now
                )

            logger.info(
                f"Bulk deleted {count} test executions from run test {run_test_id}"
            )

            return Response(
                {
                    "message": f"Successfully deleted {count} test execution(s).",
                    "run_test_id": str(run_test_id),
                    "deleted_count": count,
                    "deleted_ids": deleted_ids,
                },
                status=status.HTTP_200_OK,
            )

        except Http404:
            return self._gm.not_found("Run test not found")
        except Exception as e:
            logger.error(f"Error in bulk test execution delete: {str(e)}")
            traceback.print_exc()
            return self._gm.internal_server_error_response(
                "Failed to delete test executions"
            )


class CallExecutionDeleteView(APIView):
    """
    API View to delete a specific call execution
    """

    permission_classes = [IsAuthenticated]

    @swagger_auto_schema(
        responses={
            204: CallExecutionDeleteResponseSerializer,
            404: CallExecutionErrorResponseSerializer,
            500: CallExecutionErrorResponseSerializer,
        },
    )
    def delete(self, request, call_execution_id, *args, **kwargs):
        """
        Delete a specific call execution
        """
        try:
            # Get the organization of the logged-in user
            user_organization = request_organization(request)

            if not user_organization:
                return _gm.not_found("Organization not found for the user.")

            # Get the call execution
            call_execution = get_object_or_404(
                CallExecution,
                run_test_workspace_filter(request, "test_execution__run_test"),
                id=call_execution_id,
                test_execution__run_test__organization=user_organization,
                test_execution__run_test__deleted=False,
                deleted=False,
            )

            # Soft delete the call execution
            call_execution.deleted = True
            call_execution.deleted_at = timezone.now()
            call_execution.save()

            response_serializer = CallExecutionDeleteResponseSerializer(
                {"message": "Call execution deleted successfully"}
            )
            return Response(response_serializer.data, status=status.HTTP_204_NO_CONTENT)

        except Http404:
            return _gm.not_found("Call execution not found")
        except Exception as e:
            return _gm.internal_server_error_response(
                f"Failed to delete call execution: {str(e)}"
            )


class RunTestDeleteView(APIView):
    """
    API View to delete a specific run test
    """

    permission_classes = [IsAuthenticated]

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.gm = GeneralMethods()

    @swagger_auto_schema(
        responses={
            400: ApiTextErrorResponseSerializer,
            404: ErrorResponseSerializer,
            500: ErrorResponseSerializer,
        }
    )
    def delete(self, request, run_test_id, *args, **kwargs):
        """Delete a specific run test"""
        try:
            # Get the organization of the logged-in user
            user_organization = request_organization(request)

            if not user_organization:
                return self.gm.not_found("Organization not found for the user.")

            # Get the run test
            run_test = get_object_or_404(
                RunTest,
                run_test_workspace_filter(request),
                id=run_test_id,
                organization=user_organization,
                deleted=False,
            )

            # Check if run test has any running test executions
            running_executions = TestExecution.objects.filter(
                run_test=run_test, status=TestExecution.ExecutionStatus.RUNNING
            ).exists()

            if running_executions:
                return self.gm.bad_request(
                    "Cannot delete a run test that has test executions currently running."
                )

            refusal = _environment_owned_refusal(self.gm, run_test)
            if refusal is not None:
                return refusal

            # Soft delete the run test
            _soft_delete_run_test_eval_configs(run_test)
            run_test.delete()  # This calls the custom delete method that sets deleted=True

            return Response(
                {"message": "Run test deleted successfully"}, status=status.HTTP_200_OK
            )

        except (Http404, RunTest.DoesNotExist):
            return self.gm.not_found("Run test not found")
        except Exception as e:
            return self.gm.internal_server_error_response(
                f"Failed to delete run test: {str(e)}"
            )


class RunTestComponentsUpdateView(CallersCreditUnitMixin, APIView):
    """
    API View to update components of a run test (AgentDefinition, SimulatorAgent, Scenarios)
    with scenarios replacement - maintains only the specified scenarios as final state
    """

    permission_classes = [IsAuthenticated]

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.gm = GeneralMethods()

    @validated_request(
        request_serializer=RunTestComponentsUpdateSerializer,
        responses={
            200: RunTestResponseSerializer,
            400: RunTestErrorResponseSerializer,
            404: RunTestErrorResponseSerializer,
            500: RunTestErrorResponseSerializer,
        },
        reject_unknown_fields=True,
    )
    def patch(self, request, run_test_id, *args, **kwargs):
        """Update components of a specific RunTest"""
        try:
            user_organization = request_organization(request)

            if not user_organization:
                return self.gm.not_found("Organization not found for the user.")

            # Get the run test
            run_test = get_object_or_404(
                RunTest,
                run_test_workspace_filter(request),
                id=run_test_id,
                organization=user_organization,
                deleted=False,
            )

            with transaction.atomic():
                # Track if agent version will be changed
                agent_version_changed = False
                new_agent_version = None
                data = request.validated_data

                # Update AgentDefinition if provided
                if "agent_definition_id" in data:
                    agent_definition_id = data["agent_definition_id"]
                    try:
                        agent_definition = AgentDefinition.objects.get(
                            id=agent_definition_id,
                            organization=user_organization,
                            deleted=False,
                        )
                        run_test.agent_definition = agent_definition
                        run_test.agent_version = agent_definition.latest_version
                        new_agent_version = agent_definition.latest_version
                        agent_version_changed = True
                    except AgentDefinition.DoesNotExist:
                        return self.gm.not_found("Agent definition not found")

                if "version" in data:
                    version_id = data["version"]
                    # Constrain the version to the run's (possibly just-updated)
                    # definition — a same-org version from another agent must
                    # not be pinnable here. A definition-less run has no gate to
                    # bypass, so it keeps the org-only lookup.
                    version_filters = {
                        "id": version_id,
                        "organization": user_organization,
                        "deleted": False,
                    }
                    if run_test.agent_definition_id is not None:
                        version_filters["agent_definition"] = run_test.agent_definition
                    try:
                        version = AgentVersion.objects.get(**version_filters)
                        run_test.agent_version = version
                        new_agent_version = version
                        agent_version_changed = True
                    except AgentVersion.DoesNotExist:
                        return self.gm.not_found(
                            "Agent version not found for the selected agent definition."
                        )

                # Update SimulatorAgent if provided
                if "simulator_agent_id" in data:
                    simulator_agent_id = data["simulator_agent_id"]
                    try:
                        simulator_agent = SimulatorAgent.objects.get(
                            run_test_simulator_agent_scope(run_test),
                            id=simulator_agent_id,
                            organization=user_organization,
                            deleted=False,
                        )
                        run_test.simulator_agent = simulator_agent
                    except SimulatorAgent.DoesNotExist:
                        return self.gm.not_found("Simulator agent not found")

                # Handle scenarios - replace with new list to maintain only specified scenarios as final state
                if "scenarios" in data:
                    scenario_ids = data["scenarios"]

                    # Validate scenarios data structure
                    if not isinstance(scenario_ids, list):
                        return self.gm.bad_request(
                            "Scenarios must be provided as an array of scenario IDs"
                        )

                    # Validate that all scenarios exist and belong to the organization
                    scenarios_to_set = Scenarios.objects.filter(
                        id__in=scenario_ids,
                        organization=user_organization,
                        deleted=False,
                    )

                    if len(scenarios_to_set) != len(scenario_ids):
                        found_ids = set(scenarios_to_set.values_list("id", flat=True))
                        missing_ids = set(scenario_ids) - found_ids
                        return self.gm.not_found(
                            f"Scenarios not found: {list(missing_ids)}"
                        )

                    # Replace all scenarios with the new list to maintain only specified scenarios as final state
                    run_test.scenarios.set(scenarios_to_set)

                # Update enable_tool_evaluation if provided
                if "enable_tool_evaluation" in data:
                    run_test.enable_tool_evaluation = data["enable_tool_evaluation"]

                # Validate that if tool evaluation is enabled, agent has required api_key and assistant_id
                if run_test.enable_tool_evaluation:
                    # Determine which agent version to check
                    agent_version_to_check = (
                        new_agent_version
                        if agent_version_changed
                        else run_test.agent_version
                    )

                    if agent_version_to_check and run_test.agent_definition:
                        from simulate.services.hosted_runner import (
                            agent_field_for_run,
                        )

                        # Check the exact version this update is about to pin
                        # (may not be run_test.agent_version yet), not the
                        # definition column.
                        agent_type = agent_field_for_run(
                            run_test,
                            "agent_type",
                            run_test.agent_definition.agent_type,
                            agent_version=agent_version_to_check,
                        )
                        if (
                            not agent_type
                            or agent_type == AgentDefinition.AgentTypeChoices.VOICE
                        ):
                            api_key = resolve_api_key_for_version(
                                agent_version_to_check
                            )
                            assistant_id = None
                            try:
                                creds = agent_version_to_check.credentials
                                if creds:
                                    assistant_id = creds.assistant_id
                            except AgentVersion.credentials.RelatedObjectDoesNotExist:
                                pass
                            if not assistant_id:
                                assistant_id = (
                                    agent_version_to_check.configuration_snapshot.get(
                                        "assistant_id"
                                    )
                                    if agent_version_to_check.configuration_snapshot
                                    else None
                                )

                            missing_fields = []
                            if not api_key:
                                missing_fields.append("api_key")
                            if not assistant_id:
                                missing_fields.append("assistant_id")

                            if missing_fields:
                                return self.gm.bad_request(
                                    {
                                        "error_code": "API_KEY_AND_ASSISTANT_ID_REQUIRED",
                                        "error_message": f"Tool evaluation requires agent configuration to have: {', '.join(missing_fields)}. Please update the agent definition with these fields before enabling tool evaluation.",
                                    }
                                )
                    else:
                        return self.gm.bad_request(
                            {
                                "error_code": "API_KEY_AND_ASSISTANT_ID_REQUIRED",
                                "error_message": "Tool evaluation requires an agent version to be set. Please specify an agent definition or version before enabling tool evaluation.",
                            }
                        )

                # Save the run test
                run_test.save()

                # Serialize and return the updated run test
                return Response(
                    _run_test_response_data(run_test), status=status.HTTP_200_OK
                )

        except (Http404, RunTest.DoesNotExist):
            traceback.print_exc()
            return self.gm.not_found("Run test not found")
        except Exception as e:
            traceback.print_exc()
            return self.gm.internal_server_error_response(
                f"Failed to update run test components: {str(e)}"
            )


class CallExecutionErrorLocalizerTasksView(APIView):
    """
    API View to retrieve error localizer tasks for a specific call execution
    """

    permission_classes = [IsAuthenticated]

    @swagger_auto_schema(
        responses={
            200: CallExecutionErrorLocalizerTasksResponseSerializer,
            404: CallExecutionErrorResponseSerializer,
            500: CallExecutionErrorResponseSerializer,
        },
    )
    def get(self, request, call_execution_id, *args, **kwargs):
        """Get error localizer tasks for a specific call execution"""
        try:
            # Get the organization of the logged-in user
            user_organization = request_organization(request)

            if not user_organization:
                return _gm.not_found("Organization not found for the user.")

            # Get eval_config_id from query parameters
            eval_config_id = request.query_params.get("eval_config_id")

            # Get the call execution
            call_execution = get_object_or_404(
                CallExecution,
                run_test_workspace_filter(request, "test_execution__run_test"),
                id=call_execution_id,
                test_execution__run_test__organization=user_organization,
                test_execution__run_test__deleted=False,
            )

            from model_hub.selectors.error_localizer import (
                list_error_localizer_tasks_for_call_execution,
                serialize_error_localizer_task,
            )

            call_execution_task = list_error_localizer_tasks_for_call_execution(
                call_execution.id,
                eval_config_id=eval_config_id,
                order_latest_first=True,
                skip_workspace_scope=True,
            ).first()

            error_localizer_data = []
            if call_execution_task:
                payload = serialize_error_localizer_task(
                    call_execution_task, include_eval_template=True
                )
                error_localizer_data.append(
                    ErrorLocalizerTaskResponseSerializer(payload).data
                )

            return Response(
                {
                    "call_execution_id": str(call_execution.id),
                    "error_localizer_tasks": error_localizer_data,
                    "total_tasks": len(error_localizer_data),
                },
                status=status.HTTP_200_OK,
            )

        except Http404:
            return _gm.not_found("Call execution not found")
        except Exception as e:
            return _gm.internal_server_error_response(
                f"Failed to retrieve error localizer tasks: {str(e)}"
            )


class RunTestScenariosView(APIView):
    """
    API View to get paginated scenarios for a specific run test
    """

    permission_classes = [IsAuthenticated]

    @swagger_auto_schema(
        responses={
            200: RunTestScenarioItemResponseSerializer(many=True),
            404: RunTestErrorResponseSerializer,
            500: RunTestErrorResponseSerializer,
        },
    )
    def get(self, request, run_test_id, *args, **kwargs):
        """
        Get paginated list of scenarios for a specific run test
        Query Parameters:
        - search: search string to filter scenarios by name
        - limit: number of items per page (default: 10)
        - page: page number (default: 1)
        """
        try:
            # Get the organization of the logged-in user
            user_organization = request_organization(request)

            if not user_organization:
                return _gm.not_found("Organization not found for the user.")

            # Get the run test and verify it belongs to the user's organization
            run_test = get_object_or_404(
                _readable_run_tests(request, user_organization),
                id=run_test_id,
            )

            # Get search query parameter
            search_query = request.query_params.get("search", "").strip()

            # Get scenarios for this run test (only non-deleted scenarios)
            scenarios = run_test.scenarios.filter(deleted=False).select_related(
                "dataset"
            )

            # Apply search filter if search query is provided
            if search_query:
                # Create case-insensitive regex pattern for search
                pattern = rf"(?i){re.escape(search_query)}"
                scenarios = scenarios.filter(
                    models.Q(name__regex=pattern)
                    | models.Q(source__regex=pattern)
                    | models.Q(scenario_type__regex=pattern)
                )

            # Order by creation date (newest first)
            scenarios = scenarios.order_by("-created_at")

            # Apply pagination
            paginator = ExtendedPageNumberPagination()
            result_page = paginator.paginate_queryset(scenarios, request)

            # Serialize the data with minimal fields for Bruno
            scenario_data = []
            for scenario in result_page:
                # Get the number of rows for dataset-type scenarios
                row_count = 0
                if scenario.scenario_type == "dataset" and scenario.dataset:
                    row_count = Row.objects.filter(
                        dataset=scenario.dataset, deleted=False
                    ).count()

                scenario_data.append(
                    {
                        "id": str(scenario.id),
                        "name": scenario.name,
                        "row_count": row_count,
                    }
                )

            # Return paginated response
            scenario_serializer = RunTestScenarioItemResponseSerializer(
                scenario_data, many=True
            )
            return paginator.get_paginated_response(scenario_serializer.data)

        except Http404:
            return _gm.not_found("Run test not found")
        except Exception as e:
            return _gm.internal_server_error_response(
                f"Failed to retrieve scenarios: {str(e)}"
            )


class AddEvalConfigView(APIView):
    """
    API View to add evaluation configs to a run test
    """

    permission_classes = [IsAuthenticated]

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.gm = GeneralMethods()

    @validated_request(
        tags=["Run Tests - Eval Configs"],
        operation_summary="Add evaluation configurations",
        operation_description="Adds evaluation configurations to a test run. Returns 201 with the created configs.",
        request_serializer=AddEvalConfigsRequestSerializer,
        responses={
            201: AddEvalConfigsResponseSerializer,
            400: EvalErrorResponseSerializer,
            401: "Unauthorized",
            404: EvalErrorResponseSerializer,
            500: EvalErrorResponseSerializer,
        },
        reject_unknown_fields=True,
    )
    def post(self, request, run_test_id, *args, **kwargs):
        """
        Add evaluation configs to a run test
        """
        try:
            # Get the organization of the logged-in user
            user_organization = request_organization(request)

            if not user_organization:
                return self.gm.not_found("Organization not found for the user.")

            # Get the run test and verify it belongs to the user's organization
            run_test = get_object_or_404(
                RunTest,
                run_test_workspace_filter(request),
                id=run_test_id,
                organization=user_organization,
                deleted=False,
            )

            evaluations_config = request.validated_data["evaluations_config"]

            from model_hub.services.knowledge_base_scope import KnowledgeBaseUnavailable
            from model_hub.utils.eval_knowledge_base import (
                validate_eval_configs_knowledge_bases,
            )

            try:
                validate_eval_configs_knowledge_bases(
                    evaluations_config,
                    organization=user_organization,
                    workspace=getattr(request, "workspace", None),
                )
            except KnowledgeBaseUnavailable as exc:
                return self.gm.bad_request(str(exc))

            artifact_level = harness_artifact_level(run_test.id)
            try:
                for eval_config_data in evaluations_config:
                    eval_name = (
                        eval_config_data.get("name")
                        or f"Eval-{eval_config_data.get('template_id')}"
                    )
                    require_recording_if_mapped(
                        eval_name,
                        eval_config_data.get("mapping", {}),
                        artifact_level,
                    )
            except EvalSelectionRefused as refused:
                return self.gm.bad_request(str(refused))

            # Get existing eval config names for this run test
            existing_eval_configs = SimulateEvalConfig.objects.filter(
                run_test=run_test, deleted=False
            )
            existing_names = {
                config.name for config in existing_eval_configs if config.name
            }

            created_eval_configs = []
            errors = []

            # Create SimulateEvalConfig instances from evaluations_config
            for eval_config_data in evaluations_config:
                try:
                    template_id = eval_config_data.get("template_id")

                    # Get EvalTemplate by ID
                    try:
                        eval_template = EvalTemplate.no_workspace_objects.get(
                            visible_eval_template_query(
                                user_organization,
                                getattr(request, "workspace", None),
                            ),
                            id=template_id,
                        )
                    except EvalTemplate.DoesNotExist:
                        errors.append(f"EvalTemplate with id {template_id} not found")
                        continue

                    # Get the eval name (use default if not provided)
                    eval_name = eval_config_data.get("name")
                    if not eval_name:
                        eval_name = f"Eval-{template_id}"

                    # Check if name already exists in the run test
                    if eval_name in existing_names:
                        return self.gm.bad_request(
                            f"An evaluation config with the name '{eval_name}' already exists in this run test. Please use a different name."
                        )

                    # Create SimulateEvalConfig
                    simulate_eval = SimulateEvalConfig.objects.create(
                        eval_template=eval_template,
                        name=eval_name,
                        config=with_hosted_call_context(
                            run_test.id,
                            normalize_eval_runtime_config(
                                eval_template.config,
                                eval_config_data.get("config", {}),
                            ),
                            eval_template,
                            eval_config_data.get("model", None),
                        ),
                        mapping=eval_config_data.get("mapping", {}),
                        run_test=run_test,
                        filters=eval_config_data.get("filters", []),
                        error_localizer=eval_config_data.get("error_localizer", False),
                        model=eval_config_data.get("model", None),
                        kb_id_id=eval_config_data.get("kb_id") or None,
                    )

                    # Add the new name to existing_names to prevent duplicates within the same request
                    existing_names.add(eval_name)
                    created_eval_configs.append(simulate_eval)

                except Exception as e:
                    errors.append(f"Error creating evaluation config: {str(e)}")
                    continue

            # Prepare response
            if created_eval_configs:
                response_data = {
                    "message": f"Successfully added {len(created_eval_configs)} evaluation config(s) to run test",
                    "created_eval_configs": created_eval_configs,
                    "run_test_id": str(run_test.id),
                }
                if errors:
                    response_data["warnings"] = errors

                return Response(
                    AddEvalConfigsResponseSerializer(response_data).data,
                    status=status.HTTP_201_CREATED,
                )
            else:
                return self.gm.bad_request("Failed to create any evaluation configs")

        except Http404:
            return self.gm.not_found("Run test not found")
        except Exception as e:
            return self.gm.internal_server_error_response(
                f"Failed to add evaluation configs: {str(e)}"
            )


class DeleteEvalConfigView(APIView):
    """
    API View to delete evaluation configs from a run test
    """

    permission_classes = [IsAuthenticated]

    @swagger_auto_schema(
        tags=["Run Tests - Eval Configs"],
        operation_summary="Delete evaluation configuration",
        operation_description="Soft-deletes an evaluation configuration. Cannot delete the last remaining config in the test run.",
        responses={
            200: DeleteEvalConfigResponseSerializer,
            400: EvalErrorResponseSerializer,
            401: "Unauthorized",
            404: EvalErrorResponseSerializer,
            500: EvalErrorResponseSerializer,
        },
    )
    def delete(self, request, run_test_id, eval_config_id, *args, **kwargs):
        """
        Delete an evaluation config from a run test
        """
        try:
            # Get the organization of the logged-in user
            user_organization = request_organization(request)

            if not user_organization:
                return _gm.not_found("Organization not found for the user.")

            # Get the run test and verify it belongs to the user's organization and workspace
            run_test = get_object_or_404(
                RunTest,
                run_test_workspace_filter(request),
                id=run_test_id,
                organization=user_organization,
                deleted=False,
            )

            with transaction.atomic():
                active_configs = SimulateEvalConfig.objects.select_for_update().filter(
                    run_test=run_test, deleted=False
                )
                # Ensure at least one eval config remains after deletion
                if active_configs.count() <= 1:
                    return _gm.bad_request(
                        "Cannot delete the last evaluation config. At least one evaluation config must remain."
                    )

                # Get the eval config and verify it belongs to the run test
                try:
                    eval_config = active_configs.get(id=eval_config_id)
                except SimulateEvalConfig.DoesNotExist:
                    return _gm.not_found("Evaluation config not found")

                # Soft delete the eval config
                eval_config.deleted = True
                eval_config.deleted_at = timezone.now()
                eval_config.save(update_fields=["deleted", "deleted_at"])

            return Response(
                DeleteEvalConfigResponseSerializer(
                    {"message": "Evaluation config deleted successfully"}
                ).data,
                status=status.HTTP_200_OK,
            )

        except Http404:
            return _gm.not_found("Run test not found.")
        except SimulateEvalConfig.DoesNotExist:
            return _gm.not_found("Evaluation config not found")
        except Exception as e:
            return _gm.internal_server_error_response(
                f"Failed to delete evaluation config: {str(e)}"
            )


class GetEvalConfigStructureView(APIView):
    """
    API View to get the structure of an evaluation config
    Similar to model_hub's GetEvalStructureView but for SimulateEvalConfig
    """

    permission_classes = [IsAuthenticated]

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self._gm = GeneralMethods()

    @swagger_auto_schema(
        responses={
            200: EvalConfigStructureResponseSerializer,
            404: EvalErrorResponseSerializer,
            500: EvalErrorResponseSerializer,
        },
    )
    def get(self, request, run_test_id, eval_config_id, *args, **kwargs):
        """
        Get the structure of an evaluation config
        """
        try:
            # Get the organization of the logged-in user
            user_organization = request_organization(request)

            if not user_organization:
                return self._gm.not_found("Organization not found for the user.")

            # Get the run test and verify it belongs to the user's organization
            run_test = get_object_or_404(
                RunTest,
                run_test_workspace_filter(request),
                id=run_test_id,
                organization=user_organization,
                deleted=False,
            )

            # Get the eval config and verify it belongs to the run test
            eval_config = get_object_or_404(
                SimulateEvalConfig,
                id=eval_config_id,
                run_test=run_test,
                deleted=False,
            )

            if not EvalTemplate.no_workspace_objects.filter(
                visible_eval_template_query(
                    user_organization,
                    getattr(request, "workspace", None),
                ),
                id=eval_config.eval_template_id,
                deleted=False,
            ).exists():
                return self._gm.not_found("Evaluation config not found.")

            return self._get_previously_configured_structure(
                eval_config, user_organization
            )

        except Http404:
            return self._gm.not_found("Evaluation config not found.")
        except Exception as e:
            logger.exception(f"Error in fetching eval config structure: {str(e)}")
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_GET_EVAL_STRUCTURE")
            )

    def _get_previously_configured_structure(self, eval_config, organization):
        """Get structure for a previously configured eval config"""
        try:
            template = eval_config.eval_template

            # Resolve once per request — the lookup is independent of
            # ``eval_config`` and should not live inside a per-config call
            # path where it could be re-executed.
            api_key_available = ApiKey.objects.filter(
                organization=organization, provider="openai"
            ).exists() or gateway_provider_connected(organization.id, "openai")

            # Build final_config with defaults from eval_config
            final_config = template.config.get("config", {})
            eval_config_config = (
                eval_config.config.get("config", {}) if eval_config.config else {}
            )
            function_params_schema, params = params_with_defaults_for_response(
                template.config, eval_config.config
            )
            for key in final_config:
                if key in eval_config_config:
                    final_config[key]["default"] = eval_config_config.get(key, "")

            # Build final_mapping from eval_config
            mapping = effective_simulation_mapping(template, eval_config.mapping or {})
            final_mapping = {}
            for key in template.config.get("required_keys", []):
                final_mapping[key] = mapping.get(key, "")

            eval_data = {
                "id": str(eval_config.id),
                "template_id": str(template.id),
                "name": eval_config.name,
                "reason_column": (
                    eval_config.config.get("reason_column", False)
                    if eval_config.config
                    else False
                ),
                "eval_tags": template.eval_tags,
                "description": template.description,
                "required_keys": template.config.get("required_keys", []),
                "optional_keys": template.config.get("optional_keys", []),
                "variable_keys": template.config.get("variable_keys", []),
                "run_prompt_column": template.config.get("run_prompt_column", False),
                "template_name": template.name,
                "mapping": final_mapping,
                "config": final_config,
                "params": params,
                "function_params_schema": function_params_schema,
                "models": template.config.get("models", ""),
                "selected_model": eval_config.model,
                "error_localizer": eval_config.error_localizer,
                "kb_id": str(eval_config.kb_id.id) if eval_config.kb_id else None,
                "output": template.config.get("output", ""),
                "config_params_desc": template.config.get("config_params_desc", {}),
                "config_params_option": strip_turing_from_config_options(
                    template.config.get("config_params_option", {})
                ),
                "api_key_available": api_key_available,
            }

            return self._gm.success_response({"eval": eval_data})

        except Exception as e:
            logger.exception(
                f"Error in getting previously configured structure: {str(e)}"
            )
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_GET_EVAL_STRUCTURE")
            )


class UpdateEvalConfigView(APIView):
    """
    API View to update an evaluation config with optional rerun
    Similar to model_hub's EditAndRunUserEvalView but for SimulateEvalConfig
    """

    permission_classes = [IsAuthenticated]

    # Request fields other than edit fields: run=True with nothing else is a bare rerun.
    _NOT_AN_EDIT = frozenset({"run", "test_execution_id"})

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self._gm = GeneralMethods()

    def _regrade_refusal(
        self,
        run_test,
        test_execution,
        code,
        message,
        status_code=status.HTTP_409_CONFLICT,
    ):
        logger.info(
            "eval_edit_regrade_refused",
            code=code,
            run_test_id=str(run_test.id),
            test_execution_id=str(test_execution.id),
        )
        return self._gm.custom_error_response(status_code, message, code=code)

    def _regrade_on_harness_run(
        self,
        run_test,
        test_execution,
        eval_config,
        *,
        user,
        artifact_level,
        definition_before_edit,
        bare_rerun,
    ):
        """Grade one eval again on a hosted harness run through ``regrade_run_evals``."""
        execution_id = str(test_execution.id)
        response_ids = {
            "eval_config_id": str(eval_config.id),
            "run_test_id": str(run_test.id),
            "test_execution_id": execution_id,
        }

        def refuse(code, message, status_code=status.HTTP_409_CONFLICT):
            return self._regrade_refusal(
                run_test, test_execution, code, message, status_code
            )

        from simulate.services.hosted_harness import HostedHarnessError

        try:
            call_execution_count = regrade_run_evals(
                run_test,
                [execution_id],
                {execution_id: test_execution.status},
                [str(eval_config.id)],
                harness_run=True,
                replaced_by=user,
                artifact_level=artifact_level,
                definitions={str(eval_config.id): definition_before_edit},
            )
        except (RegradeEvalNotFound, RegradeRefused):
            return refuse(
                "rerun_evals_changed",
                "This evaluation changed while the request was being made. Try again.",
            )
        except EvalSelectionRefused as refused:
            return refuse(
                "invalid",
                str(refused),
                status.HTTP_400_BAD_REQUEST,
            )
        except (RegradeNoCompletedCall, RegradeNoCalls) as refused:
            return refuse(
                "rerun_evals_no_completed_call",
                str(refused) or NO_COMPLETED_CALL_MESSAGE,
                status.HTTP_400_BAD_REQUEST,
            )
        except RegradeAlreadyRunning:
            if bare_rerun:
                return refuse(
                    "rerun_evals_already_running",
                    "Grading is already running on this run.",
                )
            return Response(
                EvalConfigUpdateResponseSerializer(
                    {
                        **response_ids,
                        "message": (
                            "Evaluation config updated. Grading is already running "
                            "on this run, so this change grades the next time evals "
                            "run."
                        ),
                    }
                ).data,
                status=status.HTTP_200_OK,
            )
        except HostedHarnessError as exc:
            # The service refused after the preflight passed. Nothing was
            # queued. An edit is already saved, so say so instead of
            # reporting a failed update.
            if bare_rerun:
                return refuse(exc.code, exc.message, exc.status_code)
            logger.info(
                "eval_edit_regrade_refused",
                code=exc.code,
                run_test_id=str(run_test.id),
                test_execution_id=execution_id,
            )
            return Response(
                EvalConfigUpdateResponseSerializer(
                    {
                        **response_ids,
                        "message": (
                            "Evaluation config updated. Grading did not start: "
                            f"{exc.message}"
                        ),
                    }
                ).data,
                status=status.HTTP_200_OK,
            )
        except RegradeDispatchFailed as dispatch_failed:
            if bare_rerun:
                return refuse(
                    "rerun_evals_dispatch_failed",
                    "The re-grade may not have started: dispatch failed. "
                    "The earlier results are back, and it is safe to retry.",
                    status.HTTP_500_INTERNAL_SERVER_ERROR,
                )
            return Response(
                EvalConfigUpdateResponseSerializer(
                    {
                        **response_ids,
                        "message": (
                            "Evaluation config updated. The re-grade may not have "
                            "started: dispatch failed. The earlier results are back, "
                            "and it is safe to retry."
                        ),
                        "call_execution_count": dispatch_failed.call_execution_count,
                    }
                ).data,
                status=status.HTTP_200_OK,
            )

        message = (
            "Rerun triggered successfully"
            if bare_rerun
            else "Evaluation config updated and rerun triggered successfully"
        )
        return Response(
            EvalConfigUpdateResponseSerializer(
                {
                    **response_ids,
                    "message": message,
                    "call_execution_count": call_execution_count,
                    "note": f"{call_execution_count} calls will be graded again",
                }
            ).data,
            status=status.HTTP_200_OK,
        )

    @validated_request(
        tags=["Run Tests - Eval Configs"],
        operation_summary="Update evaluation configuration",
        operation_description=(
            "Updates an evaluation configuration and optionally triggers a rerun. "
            "When run=true, test_execution_id is required."
        ),
        request_serializer=EvalConfigUpdateRequestSerializer,
        responses={
            200: EvalConfigUpdateResponseSerializer,
            400: EvalErrorResponseSerializer,
            401: "Unauthorized",
            404: EvalErrorResponseSerializer,
            409: EvalErrorResponseSerializer,
            500: EvalErrorResponseSerializer,
        },
        reject_unknown_fields=True,
    )
    def post(self, request, run_test_id, eval_config_id, *args, **kwargs):
        """
        Update an evaluation config and optionally trigger rerun
        """
        try:
            # Get the organization of the logged-in user
            user_organization = request_organization(request)

            if not user_organization:
                return _gm.not_found("Organization not found for the user.")

            validated = request.validated_data

            # Get the run test and verify it belongs to the user's organization
            run_test = get_object_or_404(
                RunTest,
                run_test_workspace_filter(request),
                id=run_test_id,
                organization=user_organization,
                deleted=False,
            )

            # Get the eval config and verify it belongs to the run test
            eval_config = get_object_or_404(
                SimulateEvalConfig.objects.select_related("eval_template"),
                id=eval_config_id,
                run_test=run_test,
                deleted=False,
            )

            run = validated.get("run", False)
            bare_rerun = run and not (set(validated) - self._NOT_AN_EDIT)
            harness_run = is_harness_run_test(run_test.id)
            eval_name = eval_config.name or "This evaluation"

            refusal = harness_column_refusal(
                eval_config, harness_run=harness_run, bare_rerun=bare_rerun
            )
            if refusal is not None:
                return self._gm.custom_error_response(
                    status.HTTP_409_CONFLICT, refusal, code=HARNESS_RESULT_COLUMN
                )

            had_mapping = has_own_mapping(eval_config)
            # The config as it stands before this edit, kept beside a verdict
            # the rerun replaces. It need not be what graded that verdict: an
            # earlier edit saved without run changed the config and kept the
            # old verdicts. The stored definition says so (not_the_grader).
            definition_before_edit = question_definition(eval_config)
            # On a harness run test that keeps no recordings, an eval reading
            # one is neither saved nor graded, as the environments API refuses
            # it. Asked before the save, so a refusal writes nothing.
            artifact_level = harness_artifact_level(run_test.id)

            test_execution: TestExecution | None = None
            if run:
                test_execution = get_object_or_404(
                    user_executions(),
                    id=validated.get("test_execution_id"),
                    run_test=run_test,
                )
                if harness_run:
                    from simulate.services.hosted_harness import HostedHarnessError

                    try:
                        preflight_harness_regrade(test_execution)
                    except HostedHarnessError as exc:
                        return self._regrade_refusal(
                            run_test,
                            test_execution,
                            exc.code,
                            exc.message,
                            exc.status_code,
                        )
                    except RegradeStillFinishing as still_finishing:
                        return self._regrade_refusal(
                            run_test,
                            test_execution,
                            "rerun_evals_still_finishing",
                            str(still_finishing),
                        )
                    except RegradeRunNotCompleted as not_completed:
                        return self._regrade_refusal(
                            run_test,
                            test_execution,
                            "rerun_evals_run_not_completed",
                            str(not_completed),
                        )
                    except RegradeNoCompletedCall as no_completed_call:
                        return self._regrade_refusal(
                            run_test,
                            test_execution,
                            "rerun_evals_no_completed_call",
                            str(no_completed_call),
                            status.HTTP_400_BAD_REQUEST,
                        )
                elif test_execution.status not in [
                    TestExecution.ExecutionStatus.COMPLETED,
                    TestExecution.ExecutionStatus.CANCELLED,
                    TestExecution.ExecutionStatus.FAILED,
                ]:
                    return self._regrade_refusal(
                        run_test,
                        test_execution,
                        "rerun_evals_run_not_completed",
                        "Only test executions with COMPLETED, CANCELLED, or FAILED status can have evaluations rerun",
                    )

            if bare_rerun:
                if harness_run and regrade_mapping(eval_config) is None:
                    return self._gm.bad_request(
                        f"{eval_name} needs at least one input mapped"
                    )
                try:
                    require_recording_if_mapped(
                        eval_name,
                        regrade_mapping(eval_config) or eval_config.mapping
                        if harness_run
                        else eval_config.mapping,
                        artifact_level,
                    )
                except EvalSelectionRefused as refused:
                    return self._gm.bad_request(str(refused))
            else:
                keep_mapping = (
                    keeps_own_mapping(eval_name)
                    if harness_run and had_mapping
                    else None
                )

                def before_save(edited):
                    if keep_mapping is not None:
                        keep_mapping(edited)
                    if harness_run and run and regrade_mapping(edited) is None:
                        raise EvalConfigEditRefused(
                            f"{eval_name} needs at least one input mapped"
                        )
                    if run or "mapping" in validated:
                        require_recording_if_mapped(
                            eval_name,
                            regrade_mapping(edited) or edited.mapping
                            if harness_run and run
                            else edited.mapping,
                            artifact_level,
                        )

                try:
                    update_eval_config(
                        eval_config,
                        validated,
                        organization=user_organization,
                        workspace=getattr(request, "workspace", None),
                        before_save=before_save,
                    )
                except (EvalConfigEditRefused, EvalSelectionRefused) as refused:
                    return self._gm.bad_request(str(refused))

            # If run is True, trigger rerun on the specified test execution
            if test_execution is not None:
                if harness_run:
                    return self._regrade_on_harness_run(
                        run_test,
                        test_execution,
                        eval_config,
                        user=request.user,
                        artifact_level=artifact_level,
                        definition_before_edit=definition_before_edit,
                        bare_rerun=bare_rerun,
                    )

                test_execution_id = validated.get("test_execution_id")

                # Only finished calls are graded; failed or cancelled ones have
                # nothing to evaluate.
                call_executions = CallExecution.objects.filter(
                    test_execution=test_execution,
                    status=CallExecution.CallStatus.COMPLETED,
                )

                if not call_executions.exists():
                    return Response(
                        EvalConfigUpdateResponseSerializer(
                            {
                                "message": "Evaluation config updated successfully. No call executions found to rerun.",
                                "eval_config_id": str(eval_config.id),
                                "run_test_id": str(run_test_id),
                                "test_execution_id": str(test_execution_id),
                            }
                        ).data,
                        status=status.HTTP_200_OK,
                    )

                call_execution_ids = [str(ce.id) for ce in call_executions]
                eval_config_ids_str = [str(eval_config.id)]

                # Every call's slot for this eval goes pending, each verdict it
                # replaces kept with the definition from before the edit.
                with transaction.atomic():
                    pended = pend_evals(
                        call_execution_ids,
                        [eval_config],
                        organization_id=run_test.organization_id,
                        workspace_id=run_test.workspace_id,
                        replaced_by=request.user,
                        definitions={str(eval_config.id): definition_before_edit},
                    )
                logger.info(
                    f"Bulk updated eval_started flag and initialized eval_outputs for "
                    f"{len(pended.calls)} call executions with eval config {eval_config.id}"
                )

                # Update test execution status to EVALUATING
                test_execution.status = TestExecution.ExecutionStatus.EVALUATING
                test_execution.picked_up_by_executor = False
                test_execution.save(update_fields=["status", "picked_up_by_executor"])

                # Trigger the Celery task to run evaluations asynchronously
                task = run_new_evals_on_call_executions_task.apply_async(
                    args=(call_execution_ids, eval_config_ids_str),
                )

                logger.info(
                    f"Triggered rerun evaluations task {task.id} for {len(call_execution_ids)} call executions "
                    f"in test execution {test_execution_id} with eval config {eval_config.id}"
                )

                return Response(
                    EvalConfigUpdateResponseSerializer(
                        {
                            "message": "Evaluation config updated and rerun triggered successfully",
                            "eval_config_id": str(eval_config.id),
                            "run_test_id": str(run_test_id),
                            "test_execution_id": str(test_execution_id),
                            "call_execution_count": len(call_execution_ids),
                            "note": f"{len(call_execution_ids)} parallel tasks will be spawned to process evaluations",
                        }
                    ).data,
                    status=status.HTTP_200_OK,
                )

            return Response(
                EvalConfigUpdateResponseSerializer(
                    {
                        "message": "Evaluation config updated successfully",
                        "eval_config_id": str(eval_config.id),
                        "run_test_id": str(run_test_id),
                    }
                ).data,
                status=status.HTTP_200_OK,
            )

        except Http404:
            return self._gm.not_found("Run test or evaluation config not found")
        except Exception as e:
            logger.exception(f"Error in updating the evaluation config: {str(e)}")
            traceback.print_exc()
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_UPDATE_EVALUATION_AND_PROCESS")
            )


_COVERED_SCENARIO_COUNT_CACHE_TTL_SECONDS = 300
_COVERED_SCENARIO_COUNT_CACHE_PREFIX = "simulate:covered_scenario_count:v1"


def _covered_scenario_count_cache_key(
    run_test_id: Any,
    *,
    execution_count: int,
    max_id: Any,
    max_created_at: Any,
    max_updated_at: Any,
    total_scenarios_sum: int = 0,
) -> str:
    created_ts = (
        max_created_at.isoformat()
        if hasattr(max_created_at, "isoformat")
        else str(max_created_at or "")
    )
    updated_ts = (
        max_updated_at.isoformat()
        if hasattr(max_updated_at, "isoformat")
        else str(max_updated_at or "")
    )
    return (
        f"{_COVERED_SCENARIO_COUNT_CACHE_PREFIX}:"
        f"{run_test_id}:{execution_count}:{max_id or ''}:{created_ts}:{updated_ts}:{total_scenarios_sum}"
    )


def _covered_scenario_count(run_test) -> int:
    """How many distinct scenarios the run test's executions have covered, over every execution.

    A harness run keeps its scenarios as ``selected_scenario_keys``: its
    ``scenario_ids`` all point at the one dataset row the environment maps to,
    so they would count as a single scenario. Runs without keys are native
    runs, where each entry in ``scenario_ids`` is a scenario of its own.
    """
    qs = user_executions().filter(run_test=run_test)
    watermark = qs.aggregate(
        execution_count=Count("id"),
        max_id=Max(Cast("id", TextField())),
        max_created_at=Max("created_at"),
        max_updated_at=Max("updated_at"),
        total_scenarios_sum=Coalesce(Sum("total_scenarios"), 0),
    )
    execution_count = int(watermark.get("execution_count") or 0)
    if execution_count == 0:
        return 0

    run_test_id = getattr(run_test, "id", run_test)
    cache_key = _covered_scenario_count_cache_key(
        run_test_id,
        execution_count=execution_count,
        max_id=watermark.get("max_id"),
        max_created_at=watermark.get("max_created_at"),
        max_updated_at=watermark.get("max_updated_at"),
        total_scenarios_sum=int(watermark.get("total_scenarios_sum") or 0),
    )
    try:
        cached = cache.get(cache_key)
    except Exception:  # noqa: BLE001 - cache lookup must fail open to DB computation
        structlog.get_logger(__name__).warning(
            "covered_scenario_count_cache_get_failed",
            run_test_id=str(run_test_id),
            exc_info=True,
        )
        cached = None
    if isinstance(cached, int) and not isinstance(cached, bool):
        return cached

    covered: set[str] = set()
    rows = qs.values_list("scenario_ids", "execution_metadata__selected_scenario_keys")
    for scenario_ids, keys in rows:
        covered.update(str(item) for item in (keys or scenario_ids or []))
    count = len(covered)

    try:
        cache.set(cache_key, count, timeout=_COVERED_SCENARIO_COUNT_CACHE_TTL_SECONDS)
    except Exception:  # noqa: BLE001 - cache write failure must not break runs polling
        structlog.get_logger(__name__).warning(
            "covered_scenario_count_cache_set_failed",
            run_test_id=str(run_test_id),
            exc_info=True,
        )
    return count


def _version_labels(labels: dict[str, Any], execution_id: Any) -> dict[str, Any]:
    """A run's pinned versions; null before versioning."""
    held = labels.get(str(execution_id)) or {}
    return {
        "environment_version": held.get("environment_version"),
        "suite_version": held.get("suite_version"),
        "pinned_agent_version": held.get("agent_version"),
        "agent_differs": bool(held.get("agent_differs")),
        "split": held.get("split"),
        "locked_version": held.get("locked_version"),
    }


MAX_EXECUTION_IDS = 100
# Summary rows are small, and the runs filter index reads them 500 at a time
# (frontend RUN_INDEX_PAGE_SIZE), so a lower global cap does not go below that.
EXECUTION_SUMMARY_MAX_PAGE_SIZE = max(500, API_MAX_PAGE_SIZE)


def _execution_summaries(request, run_test, status_filter: str) -> Response:
    """A page of the run test's executions, newest first, as id, status, agent version, stop, status reason and pins."""
    executions = (
        user_executions()
        .filter(run_test=run_test)
        .select_related("agent_version")
        .only(
            "id",
            "status",
            "created_at",
            "agent_version__version_name",
        )
        .order_by("-created_at")
    )
    if status_filter:
        executions = executions.filter(status=status_filter)
    paginator = ExtendedPageNumberPagination()
    paginator.max_page_size = EXECUTION_SUMMARY_MAX_PAGE_SIZE
    page = paginator.paginate_queryset(executions, request)
    page_list = list(page or [])
    labels = run_version_labels([e.id for e in page_list])
    stops = stop_summaries(e.id for e in page_list)
    reasons = status_reasons(page_list)
    return paginator.get_paginated_response(
        [
            {
                "id": str(e.id),
                "status": e.status.title(),
                "agent_version": (
                    e.agent_version.version_name
                    if e.agent_version_id and e.agent_version is not None
                    else None
                ),
                "stop": stops.get(str(e.id)),
                "status_reason": (
                    reason.value if (reason := reasons.get(e.id)) is not None else None
                ),
                **_version_labels(labels, e.id),
            }
            for e in page_list
        ]
    )


class RunTestExecutionsView(APIView):
    """
    API View to get test execution data for a specific run test with search and pagination
    """

    permission_classes = [IsAuthenticated]

    @swagger_auto_schema(
        # The view reads these itself and tolerates other values.
        manual_parameters=[
            openapi.Parameter(
                "page",
                openapi.IN_QUERY,
                required=False,
                type=openapi.TYPE_INTEGER,
                minimum=1,
            ),
            openapi.Parameter(
                "limit",
                openapi.IN_QUERY,
                required=False,
                type=openapi.TYPE_INTEGER,
                minimum=1,
                maximum=100,
            ),
            openapi.Parameter(
                "status",
                openapi.IN_QUERY,
                required=False,
                type=openapi.TYPE_STRING,
                enum=TestExecution.ExecutionStatus.values,
            ),
            openapi.Parameter(
                "search", openapi.IN_QUERY, required=False, type=openapi.TYPE_STRING
            ),
        ],
        responses={
            200: RunTestExecutionsResponseSerializer(),
            404: RunTestErrorResponseSerializer,
            500: RunTestErrorResponseSerializer,
        },
    )
    def get(self, request, run_test_id, *args, **kwargs):
        """
        Get test execution data for a specific run test
        Query Parameters:
        - search: search string to filter test executions by status or scenario name
        - status: filter by execution status
        - ids: optional comma-separated list of up to 100 run ids to include
        - limit: number of items per page (default: 10)
        - page: page number (default: 1)
        - summary: when true, each item carries id, status, agent version, stop,
          status reason and the pinned versions, without reading the calls; search
          does not apply
        """
        try:
            # Get the organization of the logged-in user
            user_organization = request_organization(request)

            if not user_organization:
                return _gm.not_found("Organization not found for the user.")

            # Get the run test and verify it belongs to the user's organization and workspace
            run_test = get_object_or_404(
                RunTest,
                run_test_workspace_filter(request),
                id=run_test_id,
                organization=user_organization,
                deleted=False,
            )

            # Get query parameters
            search_query = request.query_params.get("search", "").strip()
            status_filter = request.query_params.get("status", "").strip()
            if request.query_params.get("summary", "").lower() in ("1", "true"):
                return _execution_summaries(request, run_test, status_filter)

            # Get test executions for this run test with annotations to avoid N+1 queries
            # Use annotations to calculate call metrics in a single query
            # A join over "calls" does not go through the model manager, so
            # every aggregate has to leave soft-deleted calls out itself.
            visible_calls = models.Q(calls__deleted=False)
            duration_subquery = Subquery(
                CallExecution.objects.filter(test_execution=OuterRef("pk"))
                .order_by()
                .values("test_execution")
                .annotate(total=Sum("duration_seconds"))
                .values("total"),
                output_field=models.IntegerField(),
            )
            test_executions = (
                user_executions()
                .filter(run_test=run_test)
                .select_related(
                    "agent_definition",
                    "agent_version",
                )
                .annotate(
                    _duration_seconds=duration_subquery,
                    _total_calls=Count("calls", filter=visible_calls),
                    _completed_calls=Count(
                        "calls",
                        filter=visible_calls
                        & models.Q(calls__status=CallExecution.CallStatus.COMPLETED),
                    ),
                    _pending_calls=Count(
                        "calls",
                        filter=visible_calls
                        & models.Q(calls__status=CallExecution.CallStatus.PENDING),
                    ),
                    _queued_calls=Count(
                        "calls",
                        filter=visible_calls
                        & models.Q(calls__status=CallExecution.CallStatus.REGISTERED),
                    ),
                    _failed_calls=Count(
                        "calls",
                        filter=visible_calls
                        & models.Q(
                            calls__status__in=(
                                CallExecution.CallStatus.FAILED,
                                CallExecution.CallStatus.CANCELLED,
                            )
                        ),
                    ),
                    _connected_calls=Count(
                        "calls",
                        filter=visible_calls & models.Q(calls__duration_seconds__gt=0),
                    ),
                    _avg_response_time_ms=Avg(
                        "calls__response_time_ms", filter=visible_calls
                    ),
                )
            )

            # Apply search filter if search query is provided
            if search_query:
                pattern = rf"(?i){re.escape(search_query)}"
                base_executions = user_executions().filter(run_test=run_test)
                calls_match = CallExecution.objects.filter(
                    test_execution=OuterRef("pk"),
                    deleted=False,
                    scenario__name__regex=pattern,
                )

                direct_q = (
                    models.Q(status__regex=pattern)
                    | models.Q(agent_definition__agent_name__regex=pattern)
                    | models.Q(Exists(calls_match))
                )
                version_match = re.fullmatch(r"v?(\d+)", search_query, re.IGNORECASE)
                if version_match:
                    direct_q |= models.Q(
                        agent_version__version_number=int(version_match.group(1))
                    )

                direct_filtered_ids = list(
                    base_executions.filter(direct_q).values_list("id", flat=True)
                )

                # Search in scenario names by getting scenario IDs and filtering
                matching_scenario_ids = {
                    str(sid)
                    for sid in Scenarios.objects.filter(
                        organization=user_organization,
                        name__regex=pattern,
                        deleted=False,
                    ).values_list("id", flat=True)
                }

                # Also support matching execution IDs and scenario_ids JSON list.
                # An ID counts from its first 8 characters, as the page shows
                # it: a shorter text is in most random IDs by chance.
                scenario_filtered_ids = []
                search_lower = search_query.lower()
                may_be_id = len(search_lower) >= 8
                for execution_id, scenario_ids in base_executions.values_list(
                    "id", "scenario_ids"
                ):
                    if may_be_id and str(execution_id).startswith(search_lower):
                        scenario_filtered_ids.append(execution_id)
                        continue
                    if (
                        matching_scenario_ids
                        and scenario_ids
                        and any(
                            str(scenario_id) in matching_scenario_ids
                            for scenario_id in scenario_ids
                        )
                    ):
                        scenario_filtered_ids.append(execution_id)

                combined_ids = list(set(direct_filtered_ids + scenario_filtered_ids))
                test_executions = test_executions.filter(id__in=combined_ids)

            # Apply status filter if provided
            if status_filter:
                test_executions = test_executions.filter(status=status_filter)

            raw_ids = request.query_params.get("ids", "").strip()
            if raw_ids:
                try:
                    wanted = [
                        uuid.UUID(one.strip())
                        for one in raw_ids.split(",")
                        if one.strip()
                    ]
                except ValueError:
                    return _gm.bad_request(
                        "ids must be a comma-separated list of run ids."
                    )
                if len(wanted) > MAX_EXECUTION_IDS:
                    return _gm.bad_request(
                        f"ids takes at most {MAX_EXECUTION_IDS} runs."
                    )
                test_executions = test_executions.filter(id__in=wanted)

            # Order by creation date (newest first)
            test_executions = test_executions.order_by("-created_at")

            # Apply pagination
            paginator = ExtendedPageNumberPagination()
            result_page = paginator.paginate_queryset(test_executions, request)
            page_list = list(result_page or [])

            # Batch fetch scenario names for all executions in one query
            all_scenario_ids = set()
            for te in page_list:
                if te.scenario_ids:
                    all_scenario_ids.update(te.scenario_ids)

            scenario_names_map = {}
            if all_scenario_ids:
                scenarios_qs = Scenarios.objects.filter(
                    id__in=all_scenario_ids, deleted=False
                ).values("id", "name")
                scenario_names_map = {str(s["id"]): s["name"] for s in scenarios_qs}

            # Batch fetch agent turn counts for all executions in one query
            execution_ids = [te.id for te in page_list]
            receipt_outcomes = hosted_receipt_outcomes(
                execution_ids, organization_id=user_organization.id
            )
            version_labels = run_version_labels(execution_ids)
            candidates = default_baseline_candidates(run_test.id, version_labels)
            listed = {te.id for te in page_list}
            extra = [
                one
                for group in candidates.values()
                for one in group
                if one.id not in listed
            ]
            trials, scenario_rollups, graded, run_numbers = run_verdict_summaries(
                [*page_list, *extra], include_run_numbers=True
            )
            baselines = default_baselines(
                version_labels, candidates, scenario_rollups, graded, run_numbers
            )
            agent_turn_counts = {}
            chat_duration_map = {}
            token_totals_map: dict[str, int] = {}
            hosted_jobs_by_exec: dict[Any, HostedHarnessJob] = {}
            cost_summaries: dict[Any, dict[str, Any] | None] = {}
            if execution_ids:
                turn_counts_qs = (
                    ChatMessageModel.objects.filter(
                        call_execution__test_execution_id__in=execution_ids,
                        call_execution__deleted=False,
                        role=ChatMessageModel.RoleChoices.USER,
                    )
                    .values("call_execution__test_execution_id")
                    .annotate(count=Count("id"))
                )
                agent_turn_counts = {
                    str(tc["call_execution__test_execution_id"]): tc["count"]
                    for tc in turn_counts_qs
                }

                token_totals_qs = (
                    CallExecution.objects.filter(
                        test_execution_id__in=execution_ids,
                        deleted=False,
                    )
                    .order_by()
                    .values("test_execution_id")
                    .annotate(
                        total_tokens=Sum(
                            safe_json_float("conversation_metrics_data", "total_tokens")
                        )
                    )
                )
                for row in token_totals_qs:
                    raw_total = row["total_tokens"]
                    if raw_total is not None:
                        token_totals_map[str(row["test_execution_id"])] = int(
                            round(float(raw_total))
                        )

                hosted_jobs_by_exec = {
                    job.test_execution_id: job
                    for job in HostedHarnessJob.no_workspace_objects.filter(
                        test_execution_id__in=execution_ids,
                    ).defer(
                        "stage_outputs",
                        "failure",
                        "capability_snapshot",
                    )
                }
                for te in page_list:
                    te.run_test = run_test
                    TestExecution.hosted_harness_job.related.set_cached_value(
                        te, hosted_jobs_by_exec.get(te.id)
                    )
                cost_summaries = run_cost_summaries(page_list)

                # Batch fetch chat duration (first→last message) for prompt-based sims
                if run_test.source_type == RunTest.SourceTypes.PROMPT:
                    from django.db.models import Max, Min

                    chat_times_qs = (
                        ChatMessageModel.objects.filter(
                            call_execution__test_execution_id__in=execution_ids,
                            call_execution__deleted=False,
                        )
                        .values("call_execution__test_execution_id")
                        .annotate(
                            first_msg=Min("created_at"),
                            last_msg=Max("created_at"),
                        )
                    )
                    for ct in chat_times_qs:
                        te_id = str(ct["call_execution__test_execution_id"])
                        if ct["first_msg"] and ct["last_msg"]:
                            delta = ct["last_msg"] - ct["first_msg"]
                            chat_duration_map[te_id] = int(delta.total_seconds())
                        else:
                            chat_duration_map[te_id] = 0

            # Prepare response data using annotated values
            execution_data = []
            stops = stop_summaries(test_execution.id for test_execution in page_list)
            unfinished, reasons = unfinished_and_status_reasons(page_list)
            named_versions = run_agent_versions(page_list)
            capacity_queues: dict[str, dict] = {}
            waiting_job_map = {
                te.id: job.id
                for te in page_list
                if te.status
                in {
                    TestExecution.ExecutionStatus.PENDING,
                    TestExecution.ExecutionStatus.RUNNING,
                }
                and (job := hosted_jobs_by_exec.get(te.id)) is not None
                and job.state == HostedHarnessJob.State.WAITING_FOR_CAPACITY
            }
            if waiting_job_map:
                from simulate.services.sandbox_admission import (
                    batch_capacity_queue_summaries,
                )

                by_job = batch_capacity_queue_summaries(waiting_job_map.values())
                capacity_queues = {
                    str(te_id): by_job[str(job_id)]
                    for te_id, job_id in waiting_job_map.items()
                    if str(job_id) in by_job
                }

            for test_execution in page_list:
                # Use annotated values instead of querying
                # For prompt-based sims, use chat message timestamps (covers old data without duration_seconds)
                raw_duration = getattr(test_execution, "_duration_seconds", None)
                execution_duration = (
                    int(raw_duration)
                    if raw_duration is not None and raw_duration > 0
                    else None
                )
                if run_test.source_type == RunTest.SourceTypes.PROMPT:
                    duration = chat_duration_map.get(
                        str(test_execution.id),
                        execution_duration or 0,
                    )
                else:
                    duration = execution_duration or 0
                total_calls = getattr(test_execution, "_total_calls", None) or 0
                completed_calls = getattr(test_execution, "_completed_calls", None) or 0
                pending_calls = getattr(test_execution, "_pending_calls", None) or 0
                failed_calls = getattr(test_execution, "_failed_calls", None) or 0
                queued_calls = getattr(test_execution, "_queued_calls", None) or 0
                connected_calls = getattr(test_execution, "_connected_calls", None) or 0
                avg_response_time_ms = getattr(
                    test_execution, "_avg_response_time_ms", None
                )

                # Calculate derived metrics
                success_rate = (
                    round((completed_calls / total_calls * 100), 1)
                    if total_calls > 0
                    else 0
                )

                avg_response_time = 0.0
                if avg_response_time_ms is not None:
                    avg_response_time = avg_response_time_ms / 1000

                # Use batch-fetched scenario names
                scenario_names = []
                if test_execution.scenario_ids:
                    scenario_names = [
                        scenario_names_map.get(str(sid), "")
                        for sid in test_execution.scenario_ids
                        if str(sid) in scenario_names_map
                    ]
                scenarios_text = (
                    ", ".join(scenario_names) if scenario_names else "No scenarios"
                )

                # Calculate call metrics from annotated values
                execution_calls_attempted = total_calls - pending_calls - queued_calls
                execution_calls_connected_percentage = (
                    round((connected_calls / execution_calls_attempted * 100), 2)
                    if execution_calls_attempted > 0
                    else 0.0
                )

                # Handle both agent-based and prompt-based simulations
                # agent_definition and agent_version are already select_related
                agent_definition = test_execution.agent_definition
                agent_version = test_execution.agent_version

                # For prompt-based simulations, agent_definition is None
                if agent_definition or agent_version:
                    # Get agent name from the version's snapshot (historical) or agent_definition
                    if agent_version:
                        agent_version_name = agent_version.version_name
                        # Use snapshot for historical agent name, fallback to agent_definition
                        snapshot = agent_version.configuration_snapshot or {}
                        agent_definition_name = (
                            snapshot.get("agent_name")
                            or (
                                agent_version.agent_definition.agent_name
                                if agent_version.agent_definition
                                else None
                            )
                            or (
                                agent_definition.agent_name
                                if agent_definition
                                else "N/A"
                            )
                        )
                        agent_type = (
                            snapshot.get("agent_type")
                            or (
                                agent_version.agent_definition.agent_type
                                if agent_version.agent_definition
                                else None
                            )
                            or (
                                agent_definition.agent_type
                                if agent_definition
                                else AgentDefinition.AgentTypeChoices.VOICE
                            )
                        )
                    elif agent_definition:
                        # Fallback - use agent_definition directly (legacy executions)
                        named = named_versions[test_execution.id]
                        agent_version_name = named.version_name if named else "N/A"
                        agent_definition_name = agent_definition.agent_name
                        agent_type = agent_definition.agent_type
                    else:
                        agent_version_name = "N/A"
                        agent_definition_name = "N/A"
                        agent_type = AgentDefinition.AgentTypeChoices.VOICE

                    total_chats = (
                        total_calls
                        if agent_type == AgentDefinition.AgentTypeChoices.TEXT
                        else 0
                    )
                else:
                    # Prompt-based simulation
                    if run_test.prompt_version:
                        tv = str(run_test.prompt_version.template_version)
                        agent_version_name = tv if tv.startswith("v") else f"v{tv}"
                    else:
                        agent_version_name = "N/A"
                    agent_definition_name = (
                        run_test.prompt_template.name
                        if run_test.prompt_template
                        else "Prompt Simulation"
                    )
                    agent_type = "TEXT"  # Prompt-based simulations are always TEXT
                    total_chats = total_calls  # All calls are chats for prompt-based

                # Use batch-fetched agent turn count
                total_number_of_fagi_agent_turns = agent_turn_counts.get(
                    str(test_execution.id), 0
                )

                execution_data.append(
                    {
                        "id": str(test_execution.id),
                        "status": test_execution.status.title(),
                        "scenarios": scenarios_text,
                        "start_time": (
                            test_execution.started_at.isoformat()
                            if test_execution.started_at
                            else None
                        ),
                        "duration": int(duration),
                        "error_reason": test_execution.error_reason,
                        "success_rate": round(success_rate, 2),
                        "avg_response_time": round(avg_response_time, 3),
                        "calls": total_calls,
                        "calls_attempted": execution_calls_attempted,
                        "connected_calls": connected_calls,
                        "agent_version": agent_version_name,
                        "agent_definition": agent_definition_name,
                        "calls_connected_percentage": execution_calls_connected_percentage,
                        "total_chats": total_chats,
                        "agent_type": agent_type,
                        "total_number_of_fagi_agent_turns": total_number_of_fagi_agent_turns,
                        "source_type": run_test.source_type,
                        "scenario_keys": list(
                            (test_execution.execution_metadata or {}).get(
                                "selected_scenario_keys"
                            )
                            or []
                        ),
                        "selected_scenarios": test_execution.total_scenarios,
                        "trials": test_execution.trials,
                        "total_calls": total_calls,
                        "completed_calls": completed_calls,
                        "failed_calls": failed_calls,
                        "pending_calls": max(
                            total_calls - completed_calls - failed_calls, 0
                        ),
                        "completed_at": (
                            test_execution.completed_at.isoformat()
                            if test_execution.completed_at
                            else None
                        ),
                        **outcome_fields(
                            status=test_execution.status,
                            receipts=receipt_outcomes.get(test_execution.id),
                            calls={
                                "completed": completed_calls,
                                "failed": failed_calls,
                            },
                        ),
                        **trials[test_execution.id],
                        **scenario_rollups[test_execution.id],
                        **graded[test_execution.id],
                        **_version_labels(version_labels, test_execution.id),
                        "stop": stops.get(str(test_execution.id)),
                        "unfinished": unfinished.get(test_execution.id),
                        "status_reason": reasons.get(test_execution.id),
                        "capacity_queue": capacity_queues.get(str(test_execution.id)),
                        "run_number": run_numbers.get(test_execution.id),
                        "default_baseline": baselines.get(str(test_execution.id)),
                        "total_tokens": token_totals_map.get(str(test_execution.id)),
                        "cost": cost_summaries.get(test_execution.id),
                    }
                )

            # Return paginated response with execution data
            execution_serializer = TestExecutionItemResponseSerializer(
                execution_data, many=True
            )
            rows: Any = execution_serializer.data
            if getattr(request, "mcp_response", False):
                rows = [compact_run(row) for row in rows]
            response = paginator.get_paginated_response(rows)
            # Over every execution, not the page, so the runs summary header can
            # say how many scenarios all runs together have covered.
            response.data["covered_scenario_count"] = _covered_scenario_count(run_test)
            return response

        except Http404:
            return _gm.not_found("Run test not found.")
        except Exception as e:
            traceback.print_exc()
            return _gm.internal_server_error_response(
                f"Failed to retrieve test executions: {str(e)}"
            )


class CSVExportView(APIView):
    """
    API View to export data as CSV - supports both RunTest and TestExecution
    """

    permission_classes = [IsAuthenticated]

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.gm = GeneralMethods()

    @swagger_auto_schema(
        manual_parameters=[
            openapi.Parameter(
                "type",
                openapi.IN_QUERY,
                description="Export source type.",
                type=openapi.TYPE_STRING,
                enum=["runtest", "testexecution"],
                required=True,
            ),
            openapi.Parameter(
                "search",
                openapi.IN_QUERY,
                description="Optional call-execution search term.",
                type=openapi.TYPE_STRING,
                required=False,
            ),
            openapi.Parameter(
                "status",
                openapi.IN_QUERY,
                description="Optional call-execution status filter.",
                type=openapi.TYPE_STRING,
                required=False,
            ),
        ],
        responses={
            200: openapi.Response(
                "CSV export",
                schema=openapi.Schema(type=openapi.TYPE_FILE),
            ),
            400: ApiTextErrorResponseSerializer,
            404: ApiTextErrorResponseSerializer,
            500: ApiTextErrorResponseSerializer,
        },
    )
    def get(self, request, item_id, *args, **kwargs):
        """
        Export data as CSV based on type parameter
        Query Parameters:
        - type: 'runtest' or 'testexecution' (required)
        - search: search string to filter call executions by phone number or scenario name
        - status: filter by call execution status
        """
        try:
            # Get the organization of the logged-in user
            user_organization = request_organization(request)

            if not user_organization:
                return self.gm.not_found("Organization not found for the user.")

            # Get the type parameter
            export_type = request.query_params.get("type", "").lower().strip()

            if not export_type:
                return self.gm.bad_request(
                    "Type parameter is required. Use 'runtest' or 'testexecution'"
                )

            if export_type not in ["runtest", "testexecution"]:
                return self.gm.bad_request(
                    "Invalid type. Use 'runtest' or 'testexecution'"
                )

            # Get query parameters for filtering
            search_query = request.query_params.get("search", "").strip()
            status_filter = request.query_params.get("status", "").strip()

            if export_type == "runtest":
                # Export RunTest data
                run_test = get_object_or_404(
                    _readable_run_tests(request, user_organization),
                    id=item_id,
                )

                # Get all call executions for all test executions of this run test
                call_executions = CallExecution.objects.filter(
                    test_execution__in=user_executions().filter(run_test=run_test)
                ).select_related("scenario", "test_execution")

                filename = (
                    f"runtest_{item_id}_{timezone.now().strftime('%Y%m%d_%H%M%S')}.csv"
                )

            else:  # testexecution
                # Export TestExecution data
                test_execution = get_object_or_404(
                    TestExecution,
                    run_test_workspace_filter(request, "run_test"),
                    id=item_id,
                    run_test__organization=user_organization,
                    run_test__deleted=False,
                )

                # Get all call executions for this test execution
                call_executions = CallExecution.objects.filter(
                    test_execution=test_execution
                ).select_related("scenario", "test_execution")

                filename = f"testexecution_{item_id}_{timezone.now().strftime('%Y%m%d_%H%M%S')}.csv"

            # Apply search filter if search query is provided
            if search_query:
                pattern = rf"(?i){re.escape(search_query)}"
                call_executions = call_executions.filter(
                    models.Q(phone_number__regex=pattern)
                    | scenario_name_q("regex", pattern)
                )

            # Apply status filter if provided
            if status_filter:
                call_executions = call_executions.filter(status=status_filter)

            # Stable creation-time ordering so eval-only reruns that advance
            # updated_at do not omit or duplicate calls across paginated reads.
            ordered_calls = list(call_executions.order_by("-created_at", "-id"))
            scenario_names = call_scenario_names(ordered_calls)

            run_test_for_evals = (
                run_test if export_type == "runtest" else test_execution.run_test
            )
            # Every exported call belongs to this run test: asked once. Where
            # that cannot be answered, every row is exported withheld.
            export_keeps_recordings = _run_keeps_recordings(run_test_for_evals.id)
            live_eval_config_ids = {
                str(eid)
                for eid in SimulateEvalConfig.objects.filter(
                    run_test=run_test_for_evals
                ).values_list("id", flat=True)
            }

            # Create a CSV response
            response = HttpResponse(content_type="text/csv")
            response["Content-Disposition"] = f'attachment; filename="{filename}"'

            # Get all unique evaluation names from eval_outputs to create dynamic columns
            eval_columns = set()
            for call_execution in ordered_calls:
                for eval_config_id, eval_data in iter_live_eval_outputs(
                    call_execution.eval_outputs, live_eval_config_ids
                ):
                    eval_name = eval_data.get("name", f"Eval_{eval_config_id}")
                    eval_columns.add(eval_name)

            # Get all unique tool output names from tool_outputs to create dynamic columns
            tool_columns = set()
            for call_execution in ordered_calls:
                if call_execution.tool_outputs:
                    for (
                        tool_eval_id,
                        tool_data,
                    ) in call_execution.tool_outputs.items():
                        tool_name = tool_data.get("name", f"Tool_{tool_eval_id}")
                        tool_columns.add(tool_name)

            # Define CSV headers with dynamic evaluation columns
            fieldnames = [
                "ID",
                "Timestamp",
                "Call Type",
                "Status",
                "Duration",
                "Scenario",
                "Overall Score",
                "Response Time",
                "Audio URL",
                "Provider call ID",
            ]

            # Add evaluation columns and their reason columns in sorted order
            sorted_eval_columns = sorted(eval_columns)
            for eval_name in sorted_eval_columns:
                fieldnames.append(eval_name)
                fieldnames.append(f"{eval_name}_reason")

            # Add tool output columns (name and reason) in sorted order
            sorted_tool_columns = sorted(tool_columns)
            for tool_name in sorted_tool_columns:
                fieldnames.append(tool_name)
                fieldnames.append(f"{tool_name}_reason")

            # Create a CSV writer and neutralise formula-prefixed headers/cells;
            # a program with an API key gets the values as they are.
            writer = csv.writer(response)
            exact = wants_exact_csv_values(request)

            def csv_cells(values):
                if exact:
                    return list(values)
                return [escape_csv_cell_unless_plain(value) for value in values]

            # Write the header
            writer.writerow(csv_cells(fieldnames))

            # Write data rows
            for call_execution in ordered_calls:
                # Calculate duration
                duration = None
                duration = call_execution.duration_seconds

                # Calculate response time in seconds
                response_time = None
                if call_execution.response_time_ms is not None:
                    response_time = round(call_execution.response_time_ms / 1000, 3)

                # Determine call type
                call_type = "Outbound"  # Default
                if call_execution.call_type:
                    if "outbound" in call_execution.call_type.lower():
                        call_type = "Outbound"
                    elif "inbound" in call_execution.call_type.lower():
                        call_type = "Inbound"

                # Start with base row data
                row_data = {
                    "ID": str(call_execution.id),
                    "Timestamp": (
                        call_execution.created_at.isoformat()
                        if call_execution.created_at
                        else ""
                    ),
                    "Call Type": call_type,
                    "Status": call_execution.status,
                    "Duration": duration or "",
                    "Scenario": scenario_names[str(call_execution.id)],
                    "Overall Score": call_execution.overall_score or "",
                    "Response Time": response_time or "",
                    "Audio URL": (
                        (call_execution.recording_url or "")
                        if export_keeps_recordings
                        else ""
                    ),
                    "Provider call ID": call_execution.customer_call_id or "",
                    # 'Customer Name': call_execution.customer_number or ''
                }

                # Initialize all evaluation columns and reasons with empty values
                for eval_name in eval_columns:
                    row_data[eval_name] = ""
                    row_data[f"{eval_name}_reason"] = ""

                # Add evaluation outputs and reasons as separate columns
                for eval_config_id, eval_data in iter_live_eval_outputs(
                    call_execution.eval_outputs, live_eval_config_ids
                ):
                    eval_name = eval_data.get("name", f"Eval_{eval_config_id}")
                    eval_output = eval_data.get("output", "")
                    eval_reason = eval_data.get("reason", "")
                    row_data[eval_name] = prepare_csv_cell(eval_output)
                    row_data[f"{eval_name}_reason"] = prepare_csv_cell(eval_reason)

                # Initialize all tool output columns with empty values
                for tool_name in tool_columns:
                    row_data[tool_name] = ""
                    row_data[f"{tool_name}_reason"] = ""

                # Add tool outputs (name and reason) as separate columns
                if call_execution.tool_outputs:
                    for (
                        tool_eval_id,
                        tool_data,
                    ) in call_execution.tool_outputs.items():
                        tool_name = tool_data.get("name", f"Tool_{tool_eval_id}")
                        tool_value = tool_data.get("value", "")
                        tool_reason = tool_data.get("reason", "")
                        row_data[tool_name] = prepare_csv_cell(tool_value)
                        row_data[f"{tool_name}_reason"] = prepare_csv_cell(tool_reason)

                if not export_keeps_recordings:
                    # Every column, not only the audio URL: an eval or tool
                    # output or reason may quote one of the call's own
                    # recordings, and is served without it.
                    call_urls = recording_urls_in(call_recording_source(call_execution))
                    row_data = {
                        column: text_without_recordings(value, call_urls)
                        for column, value in row_data.items()
                    }

                writer.writerow(
                    csv_cells(row_data.get(name, "") for name in fieldnames)
                )

            return response

        except Http404:
            return self.gm.not_found("Export source not found")
        except Exception as e:
            return self.gm.internal_server_error_response(
                f"Failed to export data: {str(e)}"
            )


def _summary_eval_configs(request, run_test, organization) -> list[SimulateEvalConfig]:
    """The run's live eval configs whose template the caller may read.

    The same template scope as the run grid: built-in templates, the active
    workspace's templates (soft-deleted ones included) and the organization's
    legacy no-workspace templates on the default workspace, or on any workspace
    for an Admin/Owner.
    """
    eval_configs = list(_get_eval_configs_with_template(run_test))
    has_global_access = bool(
        hasattr(request.user, "has_global_workspace_access")
        and request.user.has_global_workspace_access(organization)
    )
    visible_template_ids = visible_eval_template_ids(
        [config.eval_template_id for config in eval_configs],
        organization.id,
        getattr(request, "workspace", None),
        has_global_workspace_access=has_global_access,
        include_deleted=True,
        include_legacy_org_level=True,
    )
    return [
        config
        for config in eval_configs
        if str(config.eval_template_id) in visible_template_ids
    ]


class RunTestEvalSummaryView(APIView):
    """
    API View to get evaluation summary statistics for a single run test
    Supports both single execution (GET) and multiple execution comparison (POST)
    """

    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    @validated_request(
        tags=["Run Tests - Eval Summary"],
        operation_summary="Get evaluation summary",
        operation_description="Returns evaluation summary statistics for a test run, optionally scoped to a single execution.",
        query_serializer=EvalSummaryFilterSerializer,
        responses={
            200: EvalSummaryResponseSerializer,
            401: "Unauthorized",
            404: EvalErrorResponseSerializer,
            500: EvalErrorResponseSerializer,
        },
        reject_unknown_fields=True,
    )
    def get(self, request, run_test_id, *args, **kwargs):
        try:
            user_organization = request_organization(request)
            if not user_organization:
                return self._gm.not_found("Organization not found for the user.")
            execution_id = request.validated_query_data.get("execution_id")

            run_test = get_object_or_404(
                RunTest,
                run_test_workspace_filter(request),
                id=run_test_id,
                organization=user_organization,
                deleted=False,
            )
            eval_configs = _summary_eval_configs(request, run_test, user_organization)

            if not eval_configs:
                return self._gm.success_response([])

            call_executions = _get_completed_call_executions(run_test, execution_id)
            template_stats = _build_template_statistics(eval_configs, call_executions)
            final_data = _calculate_final_template_summaries(template_stats)

            return self._gm.success_response(final_data)

        except Http404:
            return self._gm.not_found("Run test not found.")
        except Exception:
            print(traceback.format_exc())
            return self._gm.internal_server_error_response(
                get_error_message("UNABLE_TO_FETCH_EVAL_SUMMARY")
            )


class RunTestEvalSummaryComparisonView(APIView):
    """
    API View to get comparison evaluation summary statistics for a single run test
    """

    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    @validated_request(
        tags=["Run Tests - Eval Summary"],
        operation_summary="Compare evaluation summaries",
        operation_description="Compares evaluation summary statistics across multiple test executions.",
        query_serializer=EvalSummaryComparisonFilterSerializer,
        responses={
            200: EvalSummaryComparisonResponseSerializer,
            400: EvalErrorResponseSerializer,
            401: "Unauthorized",
            404: EvalErrorResponseSerializer,
            500: EvalErrorResponseSerializer,
        },
        reject_unknown_fields=True,
    )
    def get(self, request, run_test_id, *args, **kwargs):
        """
        Compare evaluation summary statistics across multiple executions for a single run test
        """
        try:
            user_organization = request_organization(request)
            if not user_organization:
                return self._gm.not_found("Organization not found for the user.")

            execution_ids = request.validated_query_data["execution_ids"]

            run_test = get_object_or_404(
                RunTest,
                run_test_workspace_filter(request),
                id=run_test_id,
                organization=user_organization,
                deleted=False,
            )

            eval_configs = _summary_eval_configs(request, run_test, user_organization)

            if not eval_configs:
                return self._gm.success_response({})

            comparison_results = {}

            for execution_id in execution_ids:
                call_executions = _get_completed_call_executions(run_test, execution_id)
                template_stats = _build_template_statistics(
                    eval_configs, call_executions
                )
                final_data = _calculate_final_template_summaries(template_stats)
                comparison_results[str(execution_id)] = final_data

            return self._gm.success_response(comparison_results)

        except Http404:
            return self._gm.not_found("Run test not found.")
        except Exception:
            print(traceback.format_exc())
            return self._gm.internal_server_error_response(
                get_error_message("UNABLE_TO_FETCH_EVAL_SUMMARY")
            )


def _summary_status_for_pane(test_execution):
    """The summary status the pane is told. Stored "pending" (nobody has
    asked since the verdicts last changed; any summary shown is from before
    them) is told "not_requested": no job is coming, and the old pane polled
    on pending. A summary left running by a job that is gone is told
    failed."""
    read = summary_status_as_read(test_execution)
    if read == EvalExplanationSummaryStatus.PENDING:
        return "not_requested"
    return read


class RunTestEvalExplanationSummaryView(APIView):
    """
    API View to get evaluation explanation summary statistics for a single test execution.

    GET: Returns the stored summary and its status. A read starts nothing:
    the summary is made only by the refresh below, which a person presses.
    """

    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    @swagger_auto_schema(
        responses={
            200: EvalExplanationSummaryResponseSerializer,
            404: ErrorResponseSerializer,
            500: ErrorResponseSerializer,
        },
    )
    def get(self, request, test_execution_id, *args, **kwargs):
        """Return the stored summary and its status; write and queue nothing."""
        try:
            organization = request_organization(request)
            if not organization:
                return self._gm.not_found("Organization not found for the user.")

            test_execution = get_object_or_404(
                TestExecution,
                run_test_workspace_filter(request, "run_test"),
                id=test_execution_id,
                run_test__organization=organization,
                run_test__deleted=False,
            )

            return self._gm.success_response(
                {
                    "response": test_execution.eval_explanation_summary,
                    "last_updated": test_execution.eval_explanation_summary_last_updated,
                    "status": _summary_status_for_pane(test_execution),
                }
            )

        except (TestExecution.DoesNotExist, Http404):
            return self._gm.not_found(get_error_message("TEST_EXECUTION_NOT_FOUND"))
        except Exception:
            return self._gm.internal_server_error_response(
                get_error_message("UNABLE_TO_FETCH_EVAL_REASON_SUMMARY")
            )


# A run still being graded: verdicts may still arrive, so an analysis made
# now would miss them, and a Refresh is refused until grading ends.
_STILL_GRADED = (
    TestExecution.ExecutionStatus.PENDING,
    TestExecution.ExecutionStatus.RUNNING,
    TestExecution.ExecutionStatus.EVALUATING,
    TestExecution.ExecutionStatus.CANCELLING,
)
_STILL_GRADED_MESSAGE = (
    "This run is still being graded. Refresh once grading has finished."
)


class RunTestEvalExplanationSummaryRefreshView(APIView):
    """
    API View to refresh evaluation explanation summary by recalculating it.

    POST: Triggers async recalculation of the summary
    """

    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    @validated_request(
        request_serializer=EmptyRequestSerializer,
        responses={
            200: EvalExplanationSummaryRefreshResponseSerializer,
            404: ApiTextErrorResponseSerializer,
            409: ApiTextErrorResponseSerializer,
            500: ApiTextErrorResponseSerializer,
            503: ApiTextErrorResponseSerializer,
        },
        reject_unknown_fields=True,
    )
    def post(self, request, test_execution_id, *args, **kwargs):
        """
        Refresh the evaluation explanation summary by recalculating it.
        This endpoint triggers the summary calculation task again.
        """
        try:
            organization = request_organization(request)
            if not organization:
                return self._gm.not_found("Organization not found for the user.")

            test_execution = get_object_or_404(
                TestExecution,
                run_test_workspace_filter(request, "run_test"),
                id=test_execution_id,
                run_test__organization=organization,
                run_test__deleted=False,
            )
            if test_execution.status in _STILL_GRADED:
                return self._gm.custom_error_response(
                    status.HTTP_409_CONFLICT, _STILL_GRADED_MESSAGE
                )
            # The summary's model calls start here, when a person presses
            # Refresh, and nowhere else (the Fix My Agent job makes one as a
            # step of the analysis a person started). The pane waits while
            # the status says running. The claim is one conditional write:
            # while a summary job is alive, a second press (or two at once)
            # claims nothing and queues nothing.
            before_status = test_execution.eval_explanation_summary_status
            before_stamp = test_execution.eval_explanation_summary_last_updated
            asked_at = timezone.now()
            claimed = (
                TestExecution.objects.filter(id=test_execution.id)
                .exclude(summary_job_alive(asked_at))
                .update(
                    eval_explanation_summary_status=EvalExplanationSummaryStatus.RUNNING,
                    eval_explanation_summary_last_updated=asked_at,
                )
            )
            if not claimed:
                return self._gm.success_response(
                    {"message": "A summary is already on its way"}
                )
            try:
                run_eval_summary_task.apply_async(
                    args=(str(test_execution.id), asked_at.isoformat())
                )
            except Exception as dispatch_error:
                logger.exception(
                    "eval_summary_refresh_dispatch_failed",
                    test_execution_id=str(test_execution.id),
                    error=str(dispatch_error),
                )
                # No job is coming: the summary goes back to what it was, so
                # the pane stops waiting and a current one stays current.
                # Only this press's own claim is undone.
                TestExecution.objects.filter(
                    id=test_execution.id,
                    eval_explanation_summary_status=EvalExplanationSummaryStatus.RUNNING,
                    eval_explanation_summary_last_updated=asked_at,
                ).update(
                    eval_explanation_summary_status=before_status,
                    eval_explanation_summary_last_updated=before_stamp,
                )
                return self._gm.custom_error_response(
                    status.HTTP_503_SERVICE_UNAVAILABLE,
                    "The summary could not be started. Please try again.",
                )

            return self._gm.success_response(
                {"message": "Summary refresh initiated successfully"}
            )

        except (TestExecution.DoesNotExist, Http404):
            return self._gm.not_found(get_error_message("TEST_EXECUTION_NOT_FOUND"))
        except Exception:
            return self._gm.internal_server_error_response(
                get_error_message("UNABLE_TO_REFRESH_EVAL_REASON_SUMMARY")
            )


class TestExecutionOptimiserAnalysisView(APIView):
    """
    API View to get agent optimiser analysis for a test execution.

    GET: Returns the latest optimiser analysis. A read creates nothing: an
    analysis starts only from the refresh below, which a person presses.
    """

    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    @swagger_auto_schema(
        responses={
            200: OptimiserAnalysisResponseSerializer,
            404: ApiTextErrorResponseSerializer,
            409: TestExecutionDebugAnalysisErrorSerializer,
            500: ApiTextErrorResponseSerializer,
        },
    )
    def get(self, request, test_execution_id, *args, **kwargs):
        """
        Fetch the agent optimiser analysis for a test execution.
        If not present or pending, returns status information.
        """
        try:
            organization = request_organization(request)
            if not organization:
                return self._gm.not_found("Organization not found for the user.")

            test_execution = get_object_or_404(
                user_executions(),
                run_test_workspace_filter(request, "run_test"),
                id=test_execution_id,
                run_test__organization=organization,
                run_test__deleted=False,
            )

            optimiser = current_optimiser(test_execution)
            if optimiser is None:
                # A run Debug failures' rule refuses says why on opening, so no
                # refresh is offered that would be refused. Counting its calls
                # starts nothing.
                refusal = debug_failures_refusal(test_execution)
                if refusal is not None:
                    raise refusal

            result_data = get_latest_optimiser_result(optimiser)
            # The analysis is read from the run's calls. Where the run keeps
            # no recordings, or that cannot be answered, it is served with no
            # URL at all, whichever way the result was read (finished or
            # told failed), so no recording it quotes is served.
            analysis = result_data.get("response")
            run_test_id = test_execution.run_test_id
            if analysis is not None and not _run_keeps_recordings(run_test_id):
                result_data["response"] = without_urls(without_recordings(analysis))

            return self._gm.success_response(result_data)

        except SimulationInvestigationConflict as refusal:
            return self._gm.custom_error_response(
                status.HTTP_409_CONFLICT, str(refusal), code=refusal.code
            )
        except (TestExecution.DoesNotExist, Http404):
            return self._gm.not_found(get_error_message("TEST_EXECUTION_NOT_FOUND"))
        except Exception:
            return self._gm.internal_server_error_response(
                get_error_message("UNABLE_TO_FETCH_OPTIMISER_ANALYSIS")
            )


class TestExecutionOptimiserAnalysisRefreshView(APIView):
    """
    API View to refresh agent optimiser analysis by triggering a new run.

    POST: Triggers a new optimiser analysis run
    """

    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    @validated_request(
        request_serializer=EmptyRequestSerializer,
        responses={
            200: OptimiserAnalysisRefreshResponseSerializer,
            400: ApiTextErrorResponseSerializer,
            404: ApiTextErrorResponseSerializer,
            409: TestExecutionDebugAnalysisErrorSerializer,
            500: ApiTextErrorResponseSerializer,
        },
        reject_unknown_fields=True,
    )
    def post(self, request, test_execution_id, *args, **kwargs):
        """
        Trigger a new agent optimiser analysis run.
        """
        try:
            organization = request_organization(request)
            if not organization:
                return self._gm.not_found("Organization not found for the user.")

            test_execution = get_object_or_404(
                user_executions(),
                run_test_workspace_filter(request, "run_test"),
                id=test_execution_id,
                run_test__organization=organization,
                run_test__deleted=False,
            )

            # A run still being graded is refused by Debug failures' rule in
            # the create below (409, execution_not_completed), as is any run
            # it would find nothing in.
            # Two presses at once: the run's row is locked around the check
            # and the create, so the second waits, then finds the first's
            # analysis on its way. The job is handed over after the commit.
            with transaction.atomic():
                # Found and checked above; re-read under the lock.
                test_execution = TestExecution.all_objects.select_for_update().get(
                    pk=test_execution.pk
                )
                waiting = analysis_on_its_way(current_optimiser(test_execution))
                if waiting is not None:
                    # Each analysis is a chain of paid model calls: a second
                    # press starts nothing and says how the first one stands.
                    return self._gm.success_response(
                        {
                            "message": "An analysis is already on its way",
                            "status": waiting.status,
                        }
                    )

                optimiser = get_or_create_optimiser_for_test_execution(test_execution)

                run = create_optimiser_run_for_test_execution(
                    test_execution, optimiser, prepare_input=False
                )

            if run and populate_optimiser_run_input(run, test_execution.id):
                dispatch_optimiser_run(run, test_execution.id)
                logger.info(
                    f"Created optimiser analysis run {run.id} for test execution {test_execution_id}"
                )

                return self._gm.success_response(
                    {
                        "message": "Optimiser analysis refresh initiated successfully",
                        "status": run.status,
                    }
                )
            else:
                return self._gm.bad_request(
                    "Unable to prepare input data. Ensure test execution has completed calls."
                )

        except SimulationInvestigationConflict as refusal:
            return self._gm.custom_error_response(
                status.HTTP_409_CONFLICT, str(refusal), code=refusal.code
            )
        except (TestExecution.DoesNotExist, Http404):
            return self._gm.not_found(get_error_message("TEST_EXECUTION_NOT_FOUND"))
        except Exception:
            return self._gm.internal_server_error_response(
                get_error_message("UNABLE_TO_REFRESH_OPTIMISER_ANALYSIS")
            )


def _reset_for_hosted_rerun(test_execution, call_execution) -> None:
    """Reset one call for a hosted rerun and hand that call alone to the hosted
    runner. One transaction under the execution's row lock, the lock ALK /batch
    allocation takes first, then the call's: no batch sees the call reset and
    claimable before it is the hosted runner's. The execution's other calls,
    and who records them, are left as they are. A call allocated from a
    manifest keeps its manifest identity, so /batch adopts that same call. A
    reconciled template call restores its detached row_id so the rerun builds
    and adopts that template slot."""
    from simulate.services.alk_simulate_ingestion import (
        HOSTED_RUNNER_RESULT_SINK,
        MANIFEST_CALL_METADATA_KEYS,
        with_result_sink,
    )

    with transaction.atomic():
        TestExecution.no_workspace_objects.select_for_update().get(id=test_execution.id)
        locked_call = (
            CallExecution.objects.select_for_update()
            .only("row_id", "call_metadata")
            .get(pk=call_execution.pk)
        )
        restored_row_id: uuid.UUID | None = None
        if locked_call.row_id is None and isinstance(locked_call.call_metadata, dict):
            replaced_row_id = locked_call.call_metadata.get("template_row_id_replaced")
            if replaced_row_id is not None and not isinstance(
                replaced_row_id, (bool, dict, list, tuple, set)
            ):
                with suppress(ValueError, AttributeError, TypeError):
                    restored_row_id = uuid.UUID(str(replaced_row_id).strip())
        clear_call_for_rerun(
            call_execution, keep_metadata_keys=MANIFEST_CALL_METADATA_KEYS
        )
        update_fields = ["call_metadata", "status", "updated_at"]
        if restored_row_id is not None:
            call_execution.row_id = restored_row_id
            call_execution.call_metadata = {
                **(
                    call_execution.call_metadata
                    if isinstance(call_execution.call_metadata, dict)
                    else {}
                ),
                "row_id": str(restored_row_id),
            }
            update_fields.append("row_id")
        call_execution.call_metadata = with_result_sink(
            call_execution.call_metadata, HOSTED_RUNNER_RESULT_SINK
        )
        call_execution.status = CallExecution.CallStatus.PENDING
        call_execution.save(update_fields=update_fields)


def _create_rerun_call_execution(call_execution):
    """Create new CreateCallExecution for rerun"""

    # Get the original call data from metadata
    from simulate.services.call_metadata_prompts import resolve_call_metadata_prompt

    call_metadata = call_execution.call_metadata or {}
    exec_meta = (
        getattr(call_execution.test_execution, "execution_metadata", None)
        if call_execution.test_execution_id
        else None
    )
    phone_number = call_execution.phone_number
    resolved_base_prompt = resolve_call_metadata_prompt(
        call_metadata, "base_prompt", execution_metadata=exec_meta
    )
    resolved_dynamic_prompt = resolve_call_metadata_prompt(
        call_metadata, "dynamic_prompt", execution_metadata=exec_meta
    )
    system_prompt = resolved_dynamic_prompt or resolved_base_prompt or ""
    voice_settings = call_metadata.get("voice_settings", {})

    metadata = {
        "run_test_id": str(call_execution.test_execution.run_test.id),
        "scenario_id": str(call_execution.scenario.id),
        "scenario_name": call_execution.scenario.name,
        "user_id": "system",  # Use system as default since RunTest doesn't have created_by
        "agent_definition_id": str(call_execution.test_execution.agent_definition.id),
        "organization_id": str(call_execution.test_execution.run_test.organization.id),
        "row_id": str(call_execution.row_id) if call_execution.row_id else None,
        "row_data": call_metadata.get("row_data", {}),
        "dataset_id": call_metadata.get("dataset_id"),
        "base_prompt": resolved_base_prompt,
        "dynamic_prompt": resolved_dynamic_prompt,
        "call_direction": call_metadata.get("call_direction", "inbound"),
        "user_assistant_id": call_metadata.get("user_assistant_id"),
        "user_phone_number": call_metadata.get("user_phone_number"),
    }

    # phone_number_id is only used by VAPI; LiveKit's prepare_call
    # ignores CreateCallExecution.phone_number_id entirely.
    system_provider = os.getenv("SYSTEM_VOICE_PROVIDER", "livekit")
    if system_provider == "livekit":
        phone_number_id = ""
    elif phone_number and phone_number.startswith("+91"):
        phone_number_id = VAPI_INDIAN_PHONE_NUMBER_ID or os.getenv(
            "VAPI_PHONE_NUMBER_ID"
        )
    else:
        phone_number_id = os.getenv("VAPI_PHONE_NUMBER_ID")

    metadata["call_direction"] = call_metadata.get("call_direction", "inbound")

    CreateCallExecution.objects.create(
        call_execution=call_execution,
        phone_number_id=phone_number_id,
        to_number=phone_number,
        system_prompt=system_prompt,
        metadata=metadata,
        voice_settings=voice_settings,
    )


def _hosted_execution_eligible(
    run_test, test_execution=None, *, agent_version=None
) -> bool:
    """Whether a run's execution routes to the hosted simulation runner — the
    same predicate the execute view uses. Rerun must mirror it so hosted
    executions re-dispatch through the runner instead of the native
    CallExecutionWorkflow (which would try to place a real provider call with no
    phone number and fail with "activity task failed").

    ``test_execution``, when the caller already has one (a rerun), is passed
    through the shared ``resolve_run_agent_version`` ladder so this agrees
    with the version the builder resolves for the same execution rather than
    only ever looking at ``run_test.agent_version``. ``agent_version``, when
    the caller already resolved it (the bulk rerun loop does, once per
    execution), is reused instead of resolving the ladder a second time here.
    """
    agent_definition = run_test.agent_definition
    if agent_definition is None:
        return False
    from simulate.services.hosted_runner import agent_field_for_run

    if agent_version is None:
        from simulate.services.hosted_runner import resolve_run_agent_version

        agent_version = resolve_run_agent_version(run_test, test_execution)

    agent_type = agent_field_for_run(
        run_test,
        "agent_type",
        agent_definition.agent_type,
        agent_version=agent_version,
    )
    if agent_type == AgentDefinition.AgentTypeChoices.TEXT:
        return True
    if agent_type == AgentDefinition.AgentTypeChoices.VOICE:
        if not bool(getattr(app_settings, "HOSTED_RUNNER_VOICE_ENABLED", False)):
            return False
        from simulate.services.hosted_runner import hosted_runner_supports

        return hosted_runner_supports(agent_definition, agent_version)
    return False


def _repository_harness_job_id(test_execution) -> str | None:
    """Return the ALK job owning this repository-backed execution, if any.

    The HostedHarnessJob relation is authoritative. Metadata is retained for
    detached/read-model compatibility, and the strict name fallback keeps
    already-created development runs rerunnable without redirecting native or
    provider-only simulations.
    """

    from simulate.models import HostedHarnessJob

    related_job_id = (
        HostedHarnessJob.no_workspace_objects.filter(
            test_execution_id=test_execution.id
        )
        .values_list("id", flat=True)
        .first()
    )
    if related_job_id:
        return str(related_job_id)

    metadata = test_execution.execution_metadata or {}
    explicit = str(metadata.get("harness_job_id") or "").strip()
    if re.fullmatch(r"[0-9a-fA-F-]{36}", explicit):
        return explicit
    match = re.fullmatch(
        r"harness-([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
        r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12})",
        str(test_execution.run_test.name or ""),
    )
    return match.group(1) if match else None


def _latest_repository_harness_execution(run_test):
    """Return the newest execution belonging to a saved repository harness job."""

    for execution in (
        user_executions().filter(run_test=run_test).order_by("-started_at")
    ):
        if _repository_harness_job_id(execution):
            return execution
    return None


# Refusals of a saved-environment rerun answered as the harness states them: those of
# changed credentials, and a pause of the platform telephony its calls need.
_CREDENTIALS_RERUN_REFUSALS = frozenset(
    {
        "agent_preflight_failed",
        "credential_blob_too_large",
        "platform_telephony_paused",
        "usage_limit",
        "version_not_runnable",
        "run_limit_unpriced",
        "run_limit_unavailable",
        "usage_check_failed",
    }
)


_RERUN_DISPATCH_FAILED = "Saved harness environment could not be restarted"


def _rerun_dispatch_failure_message(dispatch_error: Exception) -> str:
    """The 400 text for a failed rerun dispatch: a harness error's own message,
    never the text of any other exception, which stays in the server log."""
    from simulate.services.hosted_harness import HostedHarnessError

    if isinstance(dispatch_error, HostedHarnessError):
        return f"{_RERUN_DISPATCH_FAILED}: {dispatch_error.message}"
    return _RERUN_DISPATCH_FAILED


def _dispatch_repository_harness_rerun(
    test_execution, *, environment_values: dict[str, str]
) -> dict:
    from simulate.services.harness_provider import get_harness_provider

    job_id = _repository_harness_job_id(test_execution)
    if not job_id:
        raise ValueError("execution has no saved repository harness job")
    return get_harness_provider().rerun_saved(
        job_id,
        organization=test_execution.run_test.organization,
        workspace=test_execution.run_test.workspace,
        environment_values=environment_values,
    )


def _queued_execution_id(queued, source_execution_id) -> str:
    """The execution a saved-environment rerun queued, so a caller polls the new run
    rather than the finished one it was started from. A provider reply that names no
    execution keeps the source execution's id."""
    job = queued.get("job") if isinstance(queued, dict) else None
    new_id = job.get("test_execution_id") if isinstance(job, dict) else None
    return str(new_id or source_execution_id)


def _dispatch_hosted_rerun(test_execution, call_execution_ids=None) -> str:
    """Re-dispatch a hosted execution's rerun via the simulation runner, reusing
    the existing TestExecution id. The reset CallExecution rows (PENDING, cleared
    metadata — the ALK batch-claim gone) are re-adopted by the idempotent ALK
    ``/batch/`` ingestion.

    ``call_execution_ids`` scopes the rebuilt job to only those calls (a partial
    or single-call rerun); the runner builds exactly their cases so the SDK's
    positional case→row mapping matches the rows ``/batch`` re-adopts.

    The mode is resolved through ``resolve_run_agent_version`` (run_test pin →
    this execution's pin → latest_version) — the same ladder
    ``build_start_runner_job`` uses for the rebuilt job, so this dispatch's
    mode cannot disagree with the transport the builder derives for it.
    """
    from simulate.services.hosted_runner import (
        resolve_run_agent_version,
        resolve_runner_mode,
    )
    from simulate.temporal.client import start_simulation_runner_workflow

    # The calls it reruns were handed to the hosted runner when they were reset
    # (``_reset_for_hosted_rerun``); who records the execution's other calls is
    # left as it is.
    run_test = test_execution.run_test
    scenario_ids = [str(sid) for sid in (test_execution.scenario_ids or [])]
    agent_version = resolve_run_agent_version(run_test, test_execution)
    return start_simulation_runner_workflow(
        test_execution_id=str(test_execution.id),
        run_test_id=str(run_test.id),
        org_id=str(run_test.organization_id),
        scenario_ids=scenario_ids,
        mode=resolve_runner_mode(run_test.agent_definition, agent_version),
        simulator_id=(
            str(test_execution.simulator_agent_id)
            if test_execution.simulator_agent_id
            else None
        ),
        call_execution_ids=list(call_execution_ids or []),
    )


_EVAL_ONLY_ALREADY_RUNNING_MESSAGE = "Grading is already running on this run."
_DEADLOCK_SQLSTATE = "40P01"


def _is_deadlock(error: BaseException) -> bool:
    for source in (getattr(error, "__cause__", None), error):
        code = getattr(source, "sqlstate", None) or getattr(source, "pgcode", None)
        if code == _DEADLOCK_SQLSTATE:
            return True
    return False


_EVAL_ONLY_DISPATCH_OUTCOME_ERRORS: dict[str, str] = {
    "cancelled": "cancelled before dispatch was recorded",
    "superseded": "superseded before dispatch was recorded",
}


@dataclass(frozen=True)
class _PreparedEvalOnlyExecution:
    test_execution_id: Any
    pre_rerun_status: str
    claim_token: str
    call_execution_ids: list[str]
    failed_reruns: list[dict[str, str]]
    snapshot_ids_by_call: dict[str, Any]
    stamped_at: Any = None
    rerun_id: str | None = None


@dataclass(frozen=True)
class _EvalOnlyDispatchSummary:
    successful_reruns: list[str]
    failed_reruns: list[dict[str, str]]
    dispatch_error: str | None
    total_processed: int


class _EvalOnlyRerunAlreadyRunning(Exception):
    pass


class _EvalOnlyRerunInvalidStatus(Exception):
    def __init__(self, execution_status: str):
        self.execution_status = execution_status
        super().__init__(execution_status)


def _prepare_eval_only_rerun_for_execution(
    test_execution_id: Any,
    *,
    select_all: bool,
    call_execution_ids: list[Any],
    rerun_eval_ids: list[str],
    replacement: Replacement,
    allow_running: bool,
) -> _PreparedEvalOnlyExecution | None:
    for attempt in range(2):
        try:
            with transaction.atomic():
                # Lock bare TestExecution row (user_executions() joins nullable tables).
                locked_execution = (
                    TestExecution.objects.select_for_update()
                    .filter(id=test_execution_id)
                    .first()
                )
                if locked_execution is None:
                    raise Http404("Test execution not found")

                stamped_at = timezone.now()
                exec_meta = (
                    dict(locked_execution.execution_metadata)
                    if isinstance(locked_execution.execution_metadata, dict)
                    else {}
                )
                if (
                    locked_execution.status == TestExecution.ExecutionStatus.EVALUATING
                    or has_active_eval_only_claim(exec_meta, now=stamped_at)
                    or (
                        locked_execution.status == TestExecution.ExecutionStatus.RUNNING
                        and bool(exec_meta.get("active_rerun_workflow_id"))
                    )
                ):
                    raise _EvalOnlyRerunAlreadyRunning()

                invalid_statuses = [
                    TestExecution.ExecutionStatus.PENDING,
                    TestExecution.ExecutionStatus.CANCELLING,
                ]
                if not allow_running:
                    invalid_statuses.append(TestExecution.ExecutionStatus.RUNNING)
                if locked_execution.status in invalid_statuses:
                    raise _EvalOnlyRerunInvalidStatus(locked_execution.status)

                if select_all:
                    calls_qs = CallExecution.objects.filter(
                        test_execution_id=locked_execution.id
                    )
                    if call_execution_ids:
                        calls_qs = calls_qs.exclude(id__in=call_execution_ids)
                else:
                    calls_qs = CallExecution.objects.filter(
                        id__in=call_execution_ids,
                        test_execution_id=locked_execution.id,
                    )

                calls = list(calls_qs)
                if not calls:
                    return None

                stamp_enabled = bool(
                    getattr(
                        django_settings,
                        "EVAL_ONLY_RERUN_OWNER_STAMP_ENABLED",
                        False,
                    )
                )
                rerun_id = new_eval_only_rerun_id(stamped_at) if stamp_enabled else None

                successful_ids, failed_reruns, snapshot_ids_by_call = (
                    stage_eval_only_calls_locked(
                        calls,
                        rerun_eval_ids=rerun_eval_ids,
                        replacement=replacement,
                        now=stamped_at,
                        rerun_id=rerun_id,
                    )
                )
                pre_rerun_status = locked_execution.status
                if not successful_ids:
                    return _PreparedEvalOnlyExecution(
                        test_execution_id=locked_execution.id,
                        pre_rerun_status=pre_rerun_status,
                        claim_token="",
                        call_execution_ids=[],
                        failed_reruns=failed_reruns,
                        snapshot_ids_by_call={},
                        stamped_at=stamped_at,
                    )

                claim_token = str(uuid.uuid4())
                exec_meta.pop("active_rerun_workflow_id", None)
                exec_meta.pop("rerun_dispatch_failed", None)
                claim_payload: dict[str, Any] = {
                    "token": claim_token,
                    "claimed_at": stamped_at.isoformat(),
                }
                if rerun_id is not None:
                    claim_payload["rerun_id"] = rerun_id
                exec_meta[EVAL_ONLY_CLAIM_KEY] = claim_payload
                locked_execution.execution_metadata = exec_meta
                update_fields = ["execution_metadata"]
                if pre_rerun_status != TestExecution.ExecutionStatus.RUNNING:
                    locked_execution.status = TestExecution.ExecutionStatus.EVALUATING
                    locked_execution.picked_up_by_executor = True
                    update_fields.extend(["status", "picked_up_by_executor"])
                locked_execution.save(update_fields=update_fields)

                return _PreparedEvalOnlyExecution(
                    test_execution_id=locked_execution.id,
                    pre_rerun_status=pre_rerun_status,
                    claim_token=claim_token,
                    call_execution_ids=successful_ids,
                    failed_reruns=failed_reruns,
                    snapshot_ids_by_call=snapshot_ids_by_call,
                    stamped_at=stamped_at,
                    rerun_id=rerun_id,
                )
        except OperationalError as exc:
            if not _is_deadlock(exc):
                raise
            if attempt == 0:
                time.sleep(0.05)
                continue
            raise _EvalOnlyRerunAlreadyRunning() from exc
    raise _EvalOnlyRerunAlreadyRunning()


def _assert_no_eval_only_rerun_in_progress(test_execution_id: Any) -> None:
    with transaction.atomic():
        locked_execution = (
            TestExecution.objects.select_for_update()
            .filter(id=test_execution_id)
            .first()
        )
        if locked_execution is None:
            raise Http404("Test execution not found")
        exec_meta = (
            locked_execution.execution_metadata
            if isinstance(locked_execution.execution_metadata, dict)
            else {}
        )
        if (
            locked_execution.status == TestExecution.ExecutionStatus.EVALUATING
            or has_active_eval_only_rerun(exec_meta, now=timezone.now())
        ):
            raise _EvalOnlyRerunAlreadyRunning()


def _record_call_and_eval_dispatch_locked(
    test_execution_id: Any,
    *,
    dispatch_error_message: str | None,
    workflow_id: str | None,
    merged: bool,
) -> None:
    with transaction.atomic():
        locked_execution = (
            TestExecution.objects.select_for_update()
            .filter(id=test_execution_id)
            .first()
        )
        if locked_execution is None:
            return
        now = timezone.now()
        fresh_meta = (
            dict(locked_execution.execution_metadata)
            if isinstance(locked_execution.execution_metadata, dict)
            else {}
        )
        eval_only_active = has_active_eval_only_rerun(fresh_meta, now=now)
        update_fields = ["execution_metadata", "updated_at"]
        if dispatch_error_message:
            fresh_meta["rerun_dispatch_failed"] = dispatch_error_message
            if not eval_only_active:
                locked_execution.status = TestExecution.ExecutionStatus.FAILED
                locked_execution.picked_up_by_executor = False
                update_fields.extend(["status", "picked_up_by_executor"])
        else:
            fresh_meta.pop("rerun_dispatch_failed", None)
            locked_execution.status = TestExecution.ExecutionStatus.RUNNING
            locked_execution.picked_up_by_executor = True
            update_fields.extend(["status", "picked_up_by_executor"])
            if not merged and workflow_id and not eval_only_active:
                fresh_meta["active_rerun_workflow_id"] = workflow_id
        locked_execution.execution_metadata = fresh_meta
        locked_execution.save(update_fields=update_fields)


def _has_open_grading_calls(test_execution_id: Any, *, stamped_at: Any) -> bool:
    from simulate.services.scoring_status import (
        CALL_TERMINAL_STATUSES,
        CSAT_OPEN_STATUSES,
    )
    from simulate.utils.verdicts import is_pending_placeholder

    calls_qs = CallExecution.objects.filter(
        test_execution_id=test_execution_id,
        deleted=False,
    )
    if calls_qs.exclude(status__in=CALL_TERMINAL_STATUSES).exists():
        return True
    for outputs, metadata in calls_qs.values_list("eval_outputs", "call_metadata"):
        if isinstance(outputs, Mapping) and any(
            is_pending_placeholder(row) for row in outputs.values()
        ):
            return True
        if isinstance(metadata, Mapping) and (
            metadata.get("csat_status") in CSAT_OPEN_STATUSES
            or has_newer_eval_stamp(metadata, stamped_at)
        ):
            return True
    return False


def _try_revert_unowned_evaluating_locked(
    locked_execution: TestExecution,
    exec_meta: dict[str, Any],
    pre_rerun_status: str,
    dispatch_error_message: str,
    *,
    stamped_at: Any = None,
) -> None:
    if (
        pre_rerun_status == TestExecution.ExecutionStatus.RUNNING
        or locked_execution.status != TestExecution.ExecutionStatus.EVALUATING
        or has_active_eval_only_claim(exec_meta, now=timezone.now())
        or bool(exec_meta.get("active_rerun_workflow_id"))
        or _has_open_grading_calls(locked_execution.id, stamped_at=stamped_at)
    ):
        return
    exec_meta["rerun_dispatch_failed"] = dispatch_error_message
    locked_execution.execution_metadata = exec_meta
    locked_execution.status = pre_rerun_status
    locked_execution.picked_up_by_executor = False
    locked_execution.save(
        update_fields=["execution_metadata", "status", "picked_up_by_executor"]
    )


def _complete_eval_only_rerun_dispatch(
    test_execution_id: Any,
    claim_token: str,
    rerun_result: Mapping[str, Any],
    *,
    pre_rerun_status: str,
    call_execution_ids: list[str],
    snapshot_ids: Mapping[str, Any],
    stamped_at: Any = None,
    rerun_id: str | None = None,
) -> Literal["recorded", "cancelled", "superseded"]:
    workflow_id = rerun_result.get("workflow_id")
    outcome: Literal["recorded", "cancelled", "superseded"]

    with transaction.atomic():
        locked_execution = (
            TestExecution.objects.select_for_update()
            .filter(id=test_execution_id)
            .first()
        )
        exec_meta = (
            dict(locked_execution.execution_metadata)
            if locked_execution is not None
            and isinstance(locked_execution.execution_metadata, dict)
            else {}
        )
        claim = exec_meta.get(EVAL_ONLY_CLAIM_KEY)
        token_matches = (
            locked_execution is not None
            and isinstance(claim, Mapping)
            and claim.get("token") == claim_token
        )
        has_other_token = (
            isinstance(claim, Mapping)
            and bool(claim.get("token"))
            and claim.get("token") != claim_token
        )
        has_active_workflow = bool(exec_meta.get("active_rerun_workflow_id"))
        # A concurrent stale save of execution_metadata (e.g. grid GET writing
        # column_order) can erase our claim without another owner taking over.
        unowned_still_ours = (
            locked_execution is not None
            and not has_other_token
            and not has_active_workflow
            and (
                locked_execution.status == TestExecution.ExecutionStatus.EVALUATING
                or (
                    pre_rerun_status == TestExecution.ExecutionStatus.RUNNING
                    and locked_execution.status == TestExecution.ExecutionStatus.RUNNING
                )
            )
        )

        if locked_execution is not None and (token_matches or unowned_still_ours):
            if locked_execution.status in (
                TestExecution.ExecutionStatus.CANCELLING,
                TestExecution.ExecutionStatus.CANCELLED,
            ):
                exec_meta.pop(EVAL_ONLY_CLAIM_KEY, None)
                locked_execution.execution_metadata = exec_meta
                locked_execution.save(update_fields=["execution_metadata"])
                outcome = "cancelled"
            else:
                exec_meta.pop(EVAL_ONLY_CLAIM_KEY, None)
                if workflow_id:
                    exec_meta["active_rerun_workflow_id"] = workflow_id
                locked_execution.execution_metadata = exec_meta
                update_fields = ["execution_metadata"]
                if locked_execution.status != TestExecution.ExecutionStatus.RUNNING:
                    locked_execution.status = TestExecution.ExecutionStatus.EVALUATING
                    locked_execution.picked_up_by_executor = True
                    update_fields.extend(["status", "picked_up_by_executor"])
                locked_execution.save(update_fields=update_fields)
                outcome = "recorded"
        elif (
            locked_execution is not None
            and not has_other_token
            and not has_active_workflow
            and locked_execution.status
            in (
                TestExecution.ExecutionStatus.CANCELLING,
                TestExecution.ExecutionStatus.CANCELLED,
            )
        ):
            outcome = "cancelled"
        else:
            outcome = "superseded"

    if outcome != "recorded":
        restore_reason = _EVAL_ONLY_DISPATCH_OUTCOME_ERRORS[outcome]
        if workflow_id:
            from simulate.temporal.client import terminate_eval_only_rerun_workflow

            try:
                stopped = terminate_eval_only_rerun_workflow(
                    workflow_id,
                    call_execution_ids=call_execution_ids,
                    rerun_id=rerun_result.get("rerun_id") or rerun_id,
                    reason=restore_reason,
                )
                if not stopped:
                    logger.warning(
                        "eval_only_rerun_terminate_orphan_workflow_incomplete",
                        test_execution_id=str(test_execution_id),
                        workflow_id=workflow_id,
                        outcome=outcome,
                    )
            except Exception as exc:
                logger.warning(
                    "eval_only_rerun_terminate_orphan_workflow_failed",
                    test_execution_id=str(test_execution_id),
                    workflow_id=workflow_id,
                    outcome=outcome,
                    error=str(exc),
                )

        restore_eval_only_rerun_state(
            call_execution_ids,
            restore_reason,
            snapshot_ids=snapshot_ids,
            stamped_at=stamped_at,
            rerun_id=rerun_id,
        )

        if outcome == "superseded":
            with transaction.atomic():
                locked_execution = (
                    TestExecution.objects.select_for_update()
                    .filter(id=test_execution_id)
                    .first()
                )
                if locked_execution is not None:
                    post_meta = (
                        dict(locked_execution.execution_metadata)
                        if isinstance(locked_execution.execution_metadata, dict)
                        else {}
                    )
                    _try_revert_unowned_evaluating_locked(
                        locked_execution,
                        post_meta,
                        pre_rerun_status,
                        restore_reason,
                        stamped_at=stamped_at,
                    )

    return outcome


def _rollback_eval_only_rerun_dispatch(
    test_execution_id: Any,
    claim_token: str,
    pre_rerun_status: str,
    call_execution_ids: list[str],
    dispatch_error_message: str,
    *,
    snapshot_ids: Mapping[str, Any],
    stamped_at: Any = None,
    rerun_id: str | None = None,
) -> None:
    restore_eval_only_rerun_state(
        call_execution_ids,
        dispatch_error_message,
        snapshot_ids=snapshot_ids,
        stamped_at=stamped_at,
        rerun_id=rerun_id,
    )
    with transaction.atomic():
        locked_execution = (
            TestExecution.objects.select_for_update()
            .filter(id=test_execution_id)
            .first()
        )
        if locked_execution is None:
            return
        exec_meta = (
            dict(locked_execution.execution_metadata)
            if isinstance(locked_execution.execution_metadata, dict)
            else {}
        )
        claim = exec_meta.get(EVAL_ONLY_CLAIM_KEY)
        token_matches = isinstance(claim, Mapping) and claim.get("token") == claim_token
        if not token_matches:
            _try_revert_unowned_evaluating_locked(
                locked_execution,
                exec_meta,
                pre_rerun_status,
                dispatch_error_message,
                stamped_at=stamped_at,
            )
            return
        exec_meta.pop(EVAL_ONLY_CLAIM_KEY, None)
        exec_meta["rerun_dispatch_failed"] = dispatch_error_message
        locked_execution.execution_metadata = exec_meta
        update_fields = ["execution_metadata"]
        if (
            locked_execution.status == TestExecution.ExecutionStatus.EVALUATING
            and pre_rerun_status != TestExecution.ExecutionStatus.RUNNING
        ):
            locked_execution.status = pre_rerun_status
            locked_execution.picked_up_by_executor = False
            update_fields.extend(["status", "picked_up_by_executor"])
        locked_execution.save(update_fields=update_fields)


def _dispatch_eval_only_rerun_for_execution(
    test_execution: TestExecution,
    *,
    org_id: Any,
    prepared: _PreparedEvalOnlyExecution,
    dispatch_failed_event: str,
) -> _EvalOnlyDispatchSummary:
    successful_reruns = prepared.call_execution_ids
    failed_reruns = prepared.failed_reruns
    dispatch_error_message: str | None = None

    if successful_reruns:
        from simulate.temporal.client import rerun_call_executions

        workspace_id = test_execution.run_test.workspace_id
        workspace_id_str = str(workspace_id) if workspace_id else ""
        try:
            rerun_result = rerun_call_executions(
                test_execution_id=str(test_execution.id),
                call_execution_ids=successful_reruns,
                org_id=str(org_id),
                workspace_id=workspace_id_str,
                eval_only=True,
                active_workflow_id=None,
                rerun_id=prepared.rerun_id,
            )
        except Exception as dispatch_error:
            dispatch_error_message = str(dispatch_error)
            logger.exception(
                dispatch_failed_event,
                test_execution_id=str(test_execution.id),
                call_execution_count=len(successful_reruns),
                rerun_type="eval_only",
                error=dispatch_error_message,
            )
            _rollback_eval_only_rerun_dispatch(
                test_execution.id,
                prepared.claim_token,
                prepared.pre_rerun_status,
                successful_reruns,
                dispatch_error_message,
                snapshot_ids=prepared.snapshot_ids_by_call,
                stamped_at=prepared.stamped_at,
                rerun_id=prepared.rerun_id,
            )
        else:
            outcome = _complete_eval_only_rerun_dispatch(
                test_execution.id,
                prepared.claim_token,
                rerun_result,
                pre_rerun_status=prepared.pre_rerun_status,
                call_execution_ids=successful_reruns,
                snapshot_ids=prepared.snapshot_ids_by_call,
                stamped_at=prepared.stamped_at,
                rerun_id=prepared.rerun_id,
            )
            if outcome == "recorded":
                logger.info(
                    f"Launched RerunCoordinatorWorkflow (eval_only) "
                    f"{rerun_result.get('workflow_id')} for test execution "
                    f"{test_execution.id} ({len(successful_reruns)} calls)"
                )
            else:
                dispatch_error_message = _EVAL_ONLY_DISPATCH_OUTCOME_ERRORS[outcome]
                logger.warning(
                    "eval_only_rerun_dispatch_not_recorded",
                    test_execution_id=str(test_execution.id),
                    workflow_id=rerun_result.get("workflow_id"),
                    outcome=outcome,
                )

    response_successful_reruns = successful_reruns
    response_failed_reruns = failed_reruns
    if dispatch_error_message:
        response_successful_reruns = []
        response_failed_reruns = [
            *failed_reruns,
            *[
                {
                    "call_execution_id": call_execution_id,
                    "error": f"Async dispatch failed: {dispatch_error_message}",
                }
                for call_execution_id in successful_reruns
            ],
        ]

    return _EvalOnlyDispatchSummary(
        successful_reruns=response_successful_reruns,
        failed_reruns=response_failed_reruns,
        dispatch_error=dispatch_error_message,
        total_processed=len(successful_reruns) + len(failed_reruns),
    )


def _rerun_message(
    what: str, rerun_type: str, *, started: int, refusals: Sequence[str]
) -> str:
    """What a dispatched bulk rerun did; it only started what it really started."""
    if not started:
        reason = refusals[0] if refusals else "no call can be rerun."
        return f"Nothing was rerun ({rerun_type}): {reason}"
    if refusals:
        return (
            f"Bulk {what} rerun started ({rerun_type}); "
            f"{len(refusals)} not rerun: {refusals[0]}"
        )
    return f"Bulk {what} rerun prepared and initiated successfully ({rerun_type})"


def _skipped_execution_result(test_execution_id: Any, reason: str) -> dict[str, Any]:
    return {
        "test_execution_id": str(test_execution_id),
        "success_count": 0,
        "failure_count": 0,
        "successful_reruns": [],
        "failed_reruns": [],
        "skipped": True,
        "reason": reason,
    }


class CallExecutionRerunView(CallersCreditUnitMixin, APIView):
    """
    API View to handle bulk call execution rerun requests
    """

    permission_classes = [IsAuthenticated]

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self._gm = GeneralMethods()

    @viewer_denied("rerun calls")
    @validated_request(
        request_serializer=CallExecutionRerunSerializer,
        responses={
            200: RerunCallsResponseSerializer,
            202: RerunCallsResponseSerializer,
            400: ErrorResponseSerializer,
            402: ErrorResponseSerializer,
            404: ErrorResponseSerializer,
            409: RunLimitRefusalSerializer,
            422: RunLimitRefusalSerializer,
            500: ErrorResponseSerializer,
            503: ErrorResponseSerializer,
        },
        reject_unknown_fields=True,
        serializer_context=credit_unit_context,
    )
    def post(self, request, test_execution_id):
        """
        Rerun multiple call executions (either evaluation only or call + evaluation)

        Args:
            test_execution_id: UUID of the TestExecution containing the calls to rerun
        """
        try:
            # Get the organization of the logged-in user
            user_organization = request_organization(request)

            if not user_organization:
                return self._gm.not_found("Organization not found for the user.")

            # Get the test execution
            test_execution = get_object_or_404(
                user_executions(),
                run_test_workspace_filter(request, "run_test"),
                id=test_execution_id,
                run_test__organization=user_organization,
                run_test__deleted=False,
            )

            # Reject rerun if test execution is in a non-terminal status
            non_rerunnable_statuses = [
                TestExecution.ExecutionStatus.PENDING,
                TestExecution.ExecutionStatus.CANCELLING,
            ]
            if test_execution.status in non_rerunnable_statuses:
                return self._gm.bad_request(
                    f"Cannot rerun calls while test execution is in '{test_execution.status}' status. "
                    "Wait for it to complete or cancel it first."
                )

            rerun_type = request.validated_data["rerun_type"]
            requested_max_credits = request.validated_data.get("max_credits")
            if rerun_type != "eval_only":
                # Resume and call reruns place calls; refuse before any is queued.
                refusal = call_usage_response(
                    test_execution.run_test,
                    test_execution,
                    job_id=_repository_harness_job_id(test_execution),
                )
                if refusal is not None:
                    return refusal
            if request.validated_data.get("unfinished_only"):
                # Resume: the calls an interrupted run did not finish, in that same run.
                from simulate.selectors.run_resume import (
                    native_has_usage_refusal,
                    resumable_job,
                )
                from simulate.services.hosted_harness import (
                    HostedHarnessError,
                    resume_run,
                )
                from simulate.services.native_run_budget import (
                    resume_native_voice_run,
                )

                if resumable_job(test_execution) is None and native_has_usage_refusal(
                    test_execution
                ):
                    try:
                        resumed = resume_native_voice_run(
                            test_execution,
                            user=request.user,
                            organization=user_organization,
                            max_credits=requested_max_credits,
                            create_rerun_call_execution=_create_rerun_call_execution,
                        )
                    except HostedHarnessError as exc:
                        return Response(exc.as_dict(), status=exc.status_code)
                    return Response(
                        {
                            "message": "The calls that did not finish are running again in this run",
                            "test_execution_id": str(test_execution.id),
                            "rerun_type": rerun_type,
                            "total_processed": len(resumed),
                            "successful_reruns": [str(call_id) for call_id in resumed],
                            "failed_reruns": [],
                            "success_count": len(resumed),
                            "failure_count": 0,
                            "dispatch_error": None,
                        },
                        status=status.HTTP_202_ACCEPTED,
                    )

                try:
                    resumed = resume_run(
                        test_execution,
                        user=request.user,
                        max_credits=requested_max_credits,
                    )
                except HostedHarnessError as exc:
                    return Response(exc.as_dict(), status=exc.status_code)
                return Response(
                    {
                        "message": "The calls that did not finish are running again in this run",
                        "test_execution_id": str(test_execution.id),
                        "rerun_type": rerun_type,
                        "total_processed": len(resumed),
                        "successful_reruns": [str(call_id) for call_id in resumed],
                        "failed_reruns": [],
                        "success_count": len(resumed),
                        "failure_count": 0,
                        "dispatch_error": None,
                    },
                    status=status.HTTP_202_ACCEPTED,
                )
            select_all = request.validated_data.get("select_all", False)
            call_execution_ids = request.validated_data.get("call_execution_ids", [])

            if rerun_type == "eval_only":
                replacement = Replacement.new(request.user)
                rerun_eval_ids = runnable_eval_config_ids(test_execution.run_test_id)
                try:
                    prepared = _prepare_eval_only_rerun_for_execution(
                        test_execution.id,
                        select_all=select_all,
                        call_execution_ids=call_execution_ids,
                        rerun_eval_ids=rerun_eval_ids,
                        replacement=replacement,
                        allow_running=True,
                    )
                except _EvalOnlyRerunAlreadyRunning:
                    return self._gm.custom_error_response(
                        status.HTTP_409_CONFLICT,
                        _EVAL_ONLY_ALREADY_RUNNING_MESSAGE,
                    )
                except _EvalOnlyRerunInvalidStatus as exc:
                    return self._gm.bad_request(
                        f"Cannot rerun calls while test execution is in '{exc.execution_status}' status. "
                        "Wait for it to complete or cancel it first."
                    )

                if prepared is None:
                    return self._gm.bad_request(
                        "No call executions found that can be rerun."
                    )

                summary = _dispatch_eval_only_rerun_for_execution(
                    test_execution,
                    org_id=user_organization.id,
                    prepared=prepared,
                    dispatch_failed_event="call_execution_rerun_dispatch_failed",
                )
                response_data = {
                    "message": (
                        f"Bulk call execution rerun prepared; async dispatch failed and can be retried ({rerun_type})"
                        if summary.dispatch_error
                        else _rerun_message(
                            "call execution",
                            rerun_type,
                            started=len(summary.successful_reruns),
                            refusals=[f["error"] for f in summary.failed_reruns],
                        )
                    ),
                    "test_execution_id": str(test_execution_id),
                    "rerun_type": rerun_type,
                    "total_processed": summary.total_processed,
                    "successful_reruns": summary.successful_reruns,
                    "failed_reruns": summary.failed_reruns,
                    "success_count": len(summary.successful_reruns),
                    "failure_count": len(summary.failed_reruns),
                    "dispatch_error": summary.dispatch_error,
                }
                return Response(
                    RerunCallsResponseSerializer(response_data).data,
                    status=status.HTTP_200_OK,
                )

            # Hosted executions re-run through the simulation runner, not the
            # native CallExecutionWorkflow (call_and_eval only; eval_only reruns
            # just re-score existing transcripts). Pass this execution so the
            # eligibility check resolves the same pinned version the rerun
            # dispatch/builder will.
            is_hosted = _hosted_execution_eligible(
                test_execution.run_test, test_execution
            )

            repository_job_id = _repository_harness_job_id(test_execution)

            # Validate native CHAT/TEXT agents can only use eval_only rerun type.
            if (
                rerun_type != "eval_only"
                and not repository_job_id
                and test_execution.run_test.agent_definition
            ):
                from simulate.services.hosted_runner import agent_field_for_run

                # Same pinned version is_hosted just resolved, not the column,
                # so this guard cannot classify the run differently than the
                # eligibility check above did.
                agent_type = agent_field_for_run(
                    test_execution.run_test,
                    "agent_type",
                    test_execution.run_test.agent_definition.agent_type,
                    test_execution=test_execution,
                )
                if agent_type == AgentDefinition.AgentTypeChoices.TEXT:
                    return self._gm.bad_request(
                        "Text/Chat agents only support 'eval_only' rerun type."
                    )
                if agent_type == AgentDefinition.AgentTypeChoices.VOICE:
                    forbidden = _voice_sim_gate_response(user_organization, self._gm)
                    if forbidden is not None:
                        return forbidden

            # Get call executions to rerun
            if select_all:
                # Get all call executions for this test execution that can be rerun
                call_executions = CallExecution.objects.filter(
                    test_execution=test_execution
                )
                # If call_execution_ids are provided with select_all, exclude those IDs
                if call_execution_ids:
                    call_executions = call_executions.exclude(id__in=call_execution_ids)
            else:
                # Get specific call executions
                call_executions = CallExecution.objects.filter(
                    id__in=call_execution_ids, test_execution=test_execution
                )

            # A hosted call_and_eval rerun reuses the SAME simulation-runner
            # workflow id (USE_EXISTING); if the original is still running the
            # rerun would attach to it instead of building a fresh scoped job.
            # Only allow it once the execution is terminal.
            if (
                is_hosted
                and rerun_type == "call_and_eval"
                and test_execution.status
                in (
                    TestExecution.ExecutionStatus.RUNNING,
                    TestExecution.ExecutionStatus.EVALUATING,
                )
            ):
                return self._gm.bad_request(
                    f"Cannot rerun a hosted execution while it is '{test_execution.status}'. "
                    "Wait for it to finish, then rerun."
                )

            if not call_executions.exists():
                return self._gm.bad_request(
                    "No call executions found that can be rerun."
                )

            # A repository-backed ALK execution owns the target environment lifecycle. Its rerun
            # must go back through that saved session so Compose/processes, seed/reset, agent,
            # calls, grading and cleanup happen together. The generic hosted voice path below is
            # intentionally retained for native/connect-only/Vapi/Retell runs.
            if rerun_type == "call_and_eval" and repository_job_id:
                if not select_all or call_execution_ids:
                    # Chosen calls re-run inside this run; only a whole-suite
                    # select_all still restarts the saved environment as a new run.
                    from simulate.services.hosted_harness import (
                        HostedHarnessError,
                        rerun_calls_in_run,
                    )

                    rerun_ids = list(call_executions.values_list("id", flat=True))
                    try:
                        rerun_calls_in_run(test_execution, rerun_ids)
                    except HostedHarnessError as exc:
                        return Response(exc.as_dict(), status=exc.status_code)
                    return Response(
                        {
                            "message": "Selected calls are re-running in this run",
                            "test_execution_id": str(test_execution.id),
                            "rerun_type": rerun_type,
                            "total_processed": len(rerun_ids),
                            "successful_reruns": [
                                str(call_id) for call_id in rerun_ids
                            ],
                            "failed_reruns": [],
                            "success_count": len(rerun_ids),
                            "failure_count": 0,
                            "dispatch_error": None,
                        },
                        status=status.HTTP_202_ACCEPTED,
                    )
                try:
                    queued = _dispatch_repository_harness_rerun(
                        test_execution,
                        environment_values=request.validated_data.get(
                            "environment_values", {}
                        ),
                    )
                except Exception as dispatch_error:
                    from simulate.services.hosted_harness import (
                        HostedHarnessError,
                        is_harness_refusal,
                    )

                    if (
                        isinstance(dispatch_error, HostedHarnessError)
                        and dispatch_error.code in _CREDENTIALS_RERUN_REFUSALS
                    ):
                        return Response(
                            dispatch_error.as_dict(),
                            status=dispatch_error.status_code,
                        )
                    if is_harness_refusal(dispatch_error):
                        # A refusal of the request, not a fault: no error event.
                        logger.warning(
                            "repository_harness_rerun_dispatch_failed",
                            test_execution_id=str(test_execution.id),
                            harness_job_id=repository_job_id,
                            code=dispatch_error.code,
                        )
                    else:
                        logger.exception(
                            "repository_harness_rerun_dispatch_failed",
                            test_execution_id=str(test_execution.id),
                            harness_job_id=repository_job_id,
                        )
                    return self._gm.bad_request(
                        _rerun_dispatch_failure_message(dispatch_error)
                    )
                return Response(
                    {
                        "message": (
                            "Saved harness environment restart and full simulation rerun queued"
                        ),
                        "test_execution_id": _queued_execution_id(
                            queued, test_execution.id
                        ),
                        "rerun_type": rerun_type,
                        "total_processed": 0,
                        "harness_job_id": repository_job_id,
                        "harness_status": queued.get("status", {}),
                        "successful_reruns": [],
                        "failed_reruns": [],
                        "success_count": 0,
                        "failure_count": 0,
                        "dispatch_error": None,
                    },
                    status=status.HTTP_202_ACCEPTED,
                )

            if rerun_type == "call_and_eval":
                try:
                    _assert_no_eval_only_rerun_in_progress(test_execution.id)
                except _EvalOnlyRerunAlreadyRunning:
                    return self._gm.custom_error_response(
                        status.HTTP_409_CONFLICT,
                        _EVAL_ONLY_ALREADY_RUNNING_MESSAGE,
                    )

                from simulate.services.hosted_harness import HostedHarnessError
                from simulate.services.native_run_budget import (
                    prepare_native_chosen_call_rerun,
                )

                try:
                    prepare_native_chosen_call_rerun(test_execution.id)
                except HostedHarnessError as exc:
                    return Response(exc.as_dict(), status=exc.status_code)
                test_execution.refresh_from_db(fields=["execution_metadata"])

            # Process each call execution (call_and_eval only; eval_only returned above)
            successful_reruns = []
            failed_reruns = []
            has_pending_calls = False

            for call_execution in call_executions:
                try:
                    # Reset call data (snapshotting the prior result first).
                    # Hosted MUST use the module-level reset: it clears
                    # call_metadata — the ALK ``alk_batch_claimed`` claim plus
                    # the CSAT/eval flags — so the re-run's /batch re-adopts the
                    # row. The class-local reset (reset_to_default) leaves
                    # call_metadata intact, so the claim survives and /batch
                    # would find nothing to adopt (400 → "failed, no
                    # transcript"). That reset is fine for the native path.
                    if is_hosted:
                        _reset_for_hosted_rerun(test_execution, call_execution)
                    else:
                        # The reset and the queue record land together, so
                        # the call is never reset without its queue record.
                        with transaction.atomic():
                            self._clear_call_execution_data(call_execution)
                            # Native path only: prepare_call reads
                            # CreateCallExecution for system_prompt /
                            # voice_settings / phone. The hosted runner ignores
                            # it and drives the released SDK instead.
                            _create_rerun_call_execution(call_execution)

                    has_pending_calls = True
                    logger.info(
                        f"Rerunning call and evaluations for call execution {call_execution.id}"
                    )

                    successful_reruns.append(str(call_execution.id))

                except Exception as e:
                    logger.error(
                        f"Error rerunning call execution {call_execution.id}: {str(e)}"
                    )
                    failed_reruns.append(
                        {"call_execution_id": str(call_execution.id), "error": str(e)}
                    )

            dispatch_error_message = None

            # Update test execution status based on what we're rerunning
            if successful_reruns:
                from simulate.temporal.client import rerun_call_executions

                # Get active rerun workflow ID for merge strategy (works for any mode)
                active_workflow_id = None
                if test_execution.execution_metadata:
                    active_workflow_id = test_execution.execution_metadata.get(
                        "active_rerun_workflow_id"
                    )

                # Handle nullable workspace_id (workspace is optional on RunTest)
                workspace_id = test_execution.run_test.workspace_id
                workspace_id_str = str(workspace_id) if workspace_id else ""
                if rerun_type == "call_and_eval" and has_pending_calls:
                    # Hosted → simulation runner (existing TestExecution id);
                    # native → RerunCoordinatorWorkflow.
                    try:
                        if is_hosted:
                            workflow_id = _dispatch_hosted_rerun(
                                test_execution, successful_reruns
                            )
                            rerun_result = {
                                "merged": False,
                                "workflow_id": workflow_id,
                            }
                        else:
                            rerun_result = rerun_call_executions(
                                test_execution_id=str(test_execution.id),
                                call_execution_ids=successful_reruns,
                                org_id=str(user_organization.id),
                                workspace_id=workspace_id_str,
                                eval_only=False,
                                active_workflow_id=active_workflow_id,
                            )
                    except Exception as dispatch_error:
                        dispatch_error_message = str(dispatch_error)
                        rerun_result = {"merged": False, "workflow_id": None}
                        logger.exception(
                            "call_execution_rerun_dispatch_failed",
                            test_execution_id=str(test_execution.id),
                            call_execution_count=len(successful_reruns),
                            rerun_type=rerun_type,
                            error=dispatch_error_message,
                        )

                    if dispatch_error_message:
                        now = timezone.now()
                        CreateCallExecution.objects.filter(
                            call_execution_id__in=successful_reruns
                        ).delete()
                        CallExecution.objects.filter(id__in=successful_reruns).update(
                            status=CallExecution.CallStatus.FAILED,
                            completed_at=now,
                            ended_at=now,
                            ended_reason=(
                                "Rerun dispatch failed: "
                                f"{dispatch_error_message[:1000]}"
                            ),
                            updated_at=now,
                        )

                    raw_wf_id = rerun_result.get("workflow_id")
                    wf_id = raw_wf_id if isinstance(raw_wf_id, str) else None
                    _record_call_and_eval_dispatch_locked(
                        test_execution.id,
                        dispatch_error_message=dispatch_error_message,
                        workflow_id=wf_id,
                        merged=bool(rerun_result.get("merged")),
                    )

                    merged_info = " (merged)" if rerun_result.get("merged") else ""
                    logger.info(
                        f"Launched RerunCoordinatorWorkflow{merged_info} {rerun_result.get('workflow_id')} "
                        f"for test execution {test_execution.id}"
                    )

            response_successful_reruns = successful_reruns
            response_failed_reruns = failed_reruns
            if dispatch_error_message:
                response_successful_reruns = []
                response_failed_reruns = [
                    *failed_reruns,
                    *[
                        {
                            "call_execution_id": call_execution_id,
                            "error": f"Async dispatch failed: {dispatch_error_message}",
                        }
                        for call_execution_id in successful_reruns
                    ],
                ]

            response_data = {
                "message": (
                    f"Bulk call execution rerun prepared; async dispatch failed and can be retried ({rerun_type})"
                    if dispatch_error_message
                    else _rerun_message(
                        "call execution",
                        rerun_type,
                        started=len(response_successful_reruns),
                        refusals=[f["error"] for f in response_failed_reruns],
                    )
                ),
                "test_execution_id": str(test_execution_id),
                "rerun_type": rerun_type,
                "total_processed": len(successful_reruns) + len(failed_reruns),
                "successful_reruns": response_successful_reruns,
                "failed_reruns": response_failed_reruns,
                "success_count": len(response_successful_reruns),
                "failure_count": len(response_failed_reruns),
                "dispatch_error": dispatch_error_message,
            }
            return Response(
                RerunCallsResponseSerializer(response_data).data,
                status=status.HTTP_200_OK,
            )

        except Http404:
            return self._gm.not_found("Test execution not found")
        except Exception as e:
            logger.error(f"Error in bulk call execution rerun: {str(e)}")
            traceback.print_exc()
            return self._gm.internal_server_error_response(
                "Failed to rerun call executions"
            )

    def _clear_call_execution_data(self, call_execution: CallExecution):
        """Clear all call execution data for rerun, keeping the call's metadata."""
        clear_call_for_rerun(call_execution, clear_metadata=False)


class TestExecutionRerunView(APIView):
    """
    API View to handle bulk test execution rerun requests.
    Reruns all call executions for each specified test execution.
    """

    permission_classes = [IsAuthenticated]

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self._gm = GeneralMethods()

    def _prepare_call_executions_for_rerun_bulk(
        self, call_executions, rerun_type: str
    ) -> tuple[list[str], list[dict]]:
        """
        Prepare call executions for a call_and_eval rerun using bulk operations.

        Args:
            call_executions: QuerySet of CallExecution objects to prepare
            rerun_type: Must be "call_and_eval"

        Returns:
            tuple: (successful_rerun_ids: list[str], failed_reruns: list[dict])
        """
        from simulate.models.chat_simulator import SDKPromptChatSend
        from simulate.models.test_execution import CallTranscript

        if rerun_type != "call_and_eval":
            raise ValueError(f"Unsupported bulk preparation rerun_type: {rerun_type}")

        BATCH_SIZE = 500
        successful_reruns = []
        failed_reruns = []
        snapshots_to_create = []
        call_executions_to_update = []
        call_ids_to_delete_transcripts = []
        # Each call_and_eval call's closing attempt: its snapshot's id and how it ended, read before the reset.
        closing: dict[Any, tuple[Any, Any]] = {}
        closing_urls: dict[Any, frozenset[str]] = {}
        recordings_memo: dict[Any, Any] = {}

        for call_execution in call_executions:
            try:
                snapshot = call_snapshot(
                    call_execution, recordings_memo=recordings_memo
                )
                attempt_ending = attempt_end(call_execution)
                attempt_urls = frozenset(
                    recording_urls_in(call_recording_source(call_execution))
                )
                # Before anything is listed for delete or reset: a call that cannot
                # be queued again keeps its messages and its result.
                _create_rerun_call_execution(call_execution)
                snapshots_to_create.append(snapshot)
                closing[call_execution.id] = (snapshot.id, attempt_ending)
                closing_urls[call_execution.id] = attempt_urls
                call_ids_to_delete_transcripts.append(call_execution.id)
                call_execution.reset_to_default(save=False)
                call_executions_to_update.append(call_execution)
                successful_reruns.append(str(call_execution.id))
            except Exception as e:
                logger.error(
                    f"Error preparing call execution {call_execution.id} for rerun: {str(e)}"
                )
                failed_reruns.append(
                    {"call_execution_id": str(call_execution.id), "error": str(e)}
                )

        if snapshots_to_create or call_executions_to_update:
            with transaction.atomic():
                if call_ids_to_delete_transcripts:
                    CallTranscript.objects.filter(
                        call_execution_id__in=call_ids_to_delete_transcripts
                    ).delete()
                    ChatMessageModel.objects.filter(
                        call_execution_id__in=call_ids_to_delete_transcripts
                    ).delete()
                    SDKPromptChatSend.objects.filter(
                        call_execution_id__in=call_ids_to_delete_transcripts
                    ).delete()
                    # The earlier attempt's log: hidden, not removed.
                    hide_earlier_call_logs(call_ids_to_delete_transcripts)

                if snapshots_to_create:
                    CallExecutionSnapshot.objects.bulk_create(
                        snapshots_to_create, batch_size=BATCH_SIZE
                    )

                if call_executions_to_update:
                    current = dict(
                        CallExecution.objects.select_for_update()
                        .filter(id__in=[one.id for one in call_executions_to_update])
                        .order_by("id")
                        .values_list("id", "call_metadata")
                    )
                    for one in call_executions_to_update:
                        snapshot_id, ending = closing[one.id]
                        raw_metadata = current.get(one.id)
                        urls = closing_urls.get(one.id, frozenset())
                        urls = urls | recording_urls_in(raw_metadata)
                        strip_recordings = False
                        if urls:
                            strip_recordings = not call_recordings_kept(
                                one, recordings_memo
                            )
                        one.call_metadata = closed_attempt_metadata(
                            raw_metadata,
                            call_id=one.id,
                            snapshot_id=snapshot_id,
                            ending=ending,
                            strip_recordings=strip_recordings,
                            recording_urls=urls,
                        )
                    retire_call_investigations(call_ids_to_delete_transcripts)
                    CallExecution.objects.bulk_update(
                        call_executions_to_update,
                        [*CallExecution.RESET_FIELDS, "call_metadata"],
                        batch_size=BATCH_SIZE,
                    )

        return successful_reruns, failed_reruns

    @validated_request(
        request_serializer=TestExecutionRerunSerializer,
        responses={
            200: TestExecutionRerunResponseSerializer,
            400: ApiTextErrorResponseSerializer,
            402: ErrorResponseSerializer,
            404: ErrorResponseSerializer,
            500: ErrorResponseSerializer,
        },
        reject_unknown_fields=True,
    )
    def post(self, request, run_test_id):
        """
        Rerun multiple test executions (either evaluation only or call + evaluation).
        All call executions within each test execution are rerun.

        Args:
            run_test_id: UUID of the RunTest containing the test executions to rerun
        """
        # One replacement for every verdict this request clears.
        replacement = Replacement.new(request.user)
        try:
            user_organization = request_organization(request)

            if not user_organization:
                return self._gm.not_found("Organization not found for the user.")

            run_test = get_object_or_404(
                RunTest,
                run_test_workspace_filter(request),
                id=run_test_id,
                organization=user_organization,
                deleted=False,
            )

            rerun_type = request.validated_data["rerun_type"]
            select_all = request.validated_data.get("select_all", False)
            test_execution_ids = request.validated_data.get("test_execution_ids", [])

            # A prompt simulation has no agent to call again, so its finished chats
            # must not be reset.
            if (
                rerun_type != "eval_only"
                and run_test.source_type == RunTest.SourceTypes.PROMPT
            ):
                return self._gm.bad_request(
                    "Prompt simulations cannot be re-run from here. "
                    "Start a new run instead."
                )

            # Repository-uploaded agents carry their authoritative modality in
            # the saved ALK contract. Do not apply the native AgentDefinition
            # TEXT guard to that durable harness execution.
            repository_execution = _latest_repository_harness_execution(run_test)

            # Validate native CHAT/TEXT agents can only use eval_only rerun type.
            if (
                rerun_type != "eval_only"
                and repository_execution is None
                and run_test.agent_definition
            ):
                from simulate.services.hosted_runner import agent_field_for_run

                agent_type = agent_field_for_run(
                    run_test, "agent_type", run_test.agent_definition.agent_type
                )
                if agent_type == AgentDefinition.AgentTypeChoices.TEXT:
                    return self._gm.bad_request(
                        "Text/Chat agents only support 'eval_only' rerun type."
                    )
                if agent_type == AgentDefinition.AgentTypeChoices.VOICE:
                    forbidden = _voice_sim_gate_response(user_organization, self._gm)
                    if forbidden is not None:
                        return forbidden
            if rerun_type != "eval_only":
                refusal = call_usage_response(
                    run_test,
                    repository_execution,
                    job_id=_repository_harness_job_id(repository_execution)
                    if repository_execution
                    else None,
                )
                if refusal is not None:
                    return refusal

            # Get test executions to rerun, excluding those in non-terminal statuses
            non_rerunnable_statuses = [
                TestExecution.ExecutionStatus.PENDING,
                TestExecution.ExecutionStatus.RUNNING,
                TestExecution.ExecutionStatus.CANCELLING,
            ]
            # select_related: each execution's own pin resolution (below) reads
            # both FKs, so this avoids two extra queries per execution.
            if select_all:
                test_executions = (
                    user_executions()
                    .filter(run_test=run_test)
                    .select_related("agent_version", "run_test__agent_version")
                    .exclude(status__in=non_rerunnable_statuses)
                )
                if test_execution_ids:
                    test_executions = test_executions.exclude(id__in=test_execution_ids)
            else:
                test_executions = (
                    user_executions()
                    .filter(id__in=test_execution_ids, run_test=run_test)
                    .select_related("agent_version", "run_test__agent_version")
                    .exclude(status__in=non_rerunnable_statuses)
                )

            if not test_executions.exists():
                return self._gm.bad_request(
                    "No test executions found that can be rerun. "
                    "Executions in pending, running, or cancelling status cannot be rerun."
                )

            # The simulation-grid rerun action is a second UI route to the same operation as
            # "Run test" above. Keep repository jobs on their saved ALK lifecycle instead of
            # clearing their rows and dispatching the connector-only Temporal workflow.
            if rerun_type == "call_and_eval":
                repository_executions = [
                    execution
                    for execution in test_executions.order_by("-started_at")
                    if _repository_harness_job_id(execution)
                ]
                if repository_executions:
                    source_execution = repository_executions[0]
                    try:
                        queued = _dispatch_repository_harness_rerun(
                            source_execution, environment_values={}
                        )
                    except Exception as dispatch_error:
                        from simulate.services.hosted_harness import (
                            HostedHarnessError,
                            is_harness_refusal,
                        )

                        if (
                            isinstance(dispatch_error, HostedHarnessError)
                            and dispatch_error.code in _CREDENTIALS_RERUN_REFUSALS
                        ):
                            return Response(
                                dispatch_error.as_dict(),
                                status=dispatch_error.status_code,
                            )
                        if is_harness_refusal(dispatch_error):
                            # A refusal of the request, not a fault: no error event.
                            logger.warning(
                                "repository_harness_bulk_rerun_dispatch_failed",
                                test_execution_id=str(source_execution.id),
                                harness_job_id=_repository_harness_job_id(
                                    source_execution
                                ),
                                code=dispatch_error.code,
                            )
                        else:
                            logger.exception(
                                "repository_harness_bulk_rerun_dispatch_failed",
                                test_execution_id=str(source_execution.id),
                                harness_job_id=_repository_harness_job_id(
                                    source_execution
                                ),
                            )
                        return self._gm.bad_request(
                            _rerun_dispatch_failure_message(dispatch_error)
                        )
                    execution_ids = [
                        str(execution.id) for execution in repository_executions
                    ]
                    return Response(
                        {
                            "message": (
                                "Saved harness environment restart and full simulation rerun queued"
                            ),
                            "run_test_id": str(run_test_id),
                            "rerun_type": rerun_type,
                            "total_test_executions": len(execution_ids),
                            "results": [
                                {
                                    "test_execution_id": _queued_execution_id(
                                        queued, source_execution.id
                                    ),
                                    "success_count": len(execution_ids),
                                    "failure_count": 0,
                                    "successful_reruns": execution_ids,
                                    "failed_reruns": [],
                                    "dispatch_error": None,
                                    "harness_status": queued.get("status", {}),
                                }
                            ],
                            "overall_success_count": len(execution_ids),
                            "overall_failure_count": 0,
                        },
                        status=status.HTTP_200_OK,
                    )

            from simulate.temporal.client import rerun_call_executions

            results = []
            overall_success_count = 0
            overall_failure_count = 0
            dispatch_error_count = 0
            attempted_dispatch_count = 0
            any_evaluating_conflict = False
            rerun_eval_ids = (
                runnable_eval_config_ids(run_test.id)
                if rerun_type == "eval_only"
                else []
            )

            for test_execution in test_executions:
                # Resolved per execution (not once for the whole batch): each
                # execution can be pinned to a different version than
                # run_test's. Resolved once here and passed in so the
                # eligibility check below doesn't resolve the ladder again.
                from simulate.services.hosted_runner import (
                    resolve_run_agent_version,
                )

                resolved_version = resolve_run_agent_version(run_test, test_execution)

                if rerun_type == "eval_only":
                    try:
                        prepared = _prepare_eval_only_rerun_for_execution(
                            test_execution.id,
                            select_all=True,
                            call_execution_ids=[],
                            rerun_eval_ids=rerun_eval_ids,
                            replacement=replacement,
                            allow_running=False,
                        )
                    except _EvalOnlyRerunAlreadyRunning:
                        any_evaluating_conflict = True
                        results.append(
                            _skipped_execution_result(
                                test_execution.id, _EVAL_ONLY_ALREADY_RUNNING_MESSAGE
                            )
                        )
                        continue
                    except _EvalOnlyRerunInvalidStatus as exc:
                        results.append(
                            _skipped_execution_result(
                                test_execution.id,
                                f"Test execution is in '{exc.execution_status}' status",
                            )
                        )
                        continue
                    except Http404:
                        results.append(
                            _skipped_execution_result(
                                test_execution.id, "Test execution not found"
                            )
                        )
                        continue

                    if prepared is None:
                        results.append(
                            _skipped_execution_result(
                                test_execution.id, "No call executions found"
                            )
                        )
                        continue

                    if prepared.call_execution_ids:
                        attempted_dispatch_count += 1
                    summary = _dispatch_eval_only_rerun_for_execution(
                        test_execution,
                        org_id=user_organization.id,
                        prepared=prepared,
                        dispatch_failed_event="test_execution_rerun_dispatch_failed",
                    )
                    if summary.dispatch_error:
                        dispatch_error_count += 1
                    overall_success_count += len(summary.successful_reruns)
                    overall_failure_count += len(summary.failed_reruns)
                    results.append(
                        {
                            "test_execution_id": str(test_execution.id),
                            "success_count": len(summary.successful_reruns),
                            "failure_count": len(summary.failed_reruns),
                            "successful_reruns": summary.successful_reruns,
                            "failed_reruns": summary.failed_reruns,
                            "dispatch_error": summary.dispatch_error,
                        }
                    )
                    continue

                try:
                    _assert_no_eval_only_rerun_in_progress(test_execution.id)
                except _EvalOnlyRerunAlreadyRunning:
                    any_evaluating_conflict = True
                    results.append(
                        _skipped_execution_result(
                            test_execution.id, _EVAL_ONLY_ALREADY_RUNNING_MESSAGE
                        )
                    )
                    continue
                except Http404:
                    results.append(
                        _skipped_execution_result(
                            test_execution.id, "Test execution not found"
                        )
                    )
                    continue

                call_executions = CallExecution.objects.filter(
                    test_execution=test_execution
                )
                is_hosted = _hosted_execution_eligible(
                    run_test, test_execution, agent_version=resolved_version
                )

                if not call_executions.exists():
                    results.append(
                        {
                            "test_execution_id": str(test_execution.id),
                            "success_count": 0,
                            "failure_count": 0,
                            "successful_reruns": [],
                            "failed_reruns": [],
                            "skipped": True,
                            "reason": "No call executions found",
                        }
                    )
                    continue

                if is_hosted:
                    # Hosted call_and_eval: per-row clear (also resets
                    # call_metadata, clearing the ALK batch-claim + CSAT flags) so
                    # the simulation-runner re-dispatch re-adopts the PENDING rows.
                    successful_reruns, failed_reruns = [], []
                    for call_execution in call_executions:
                        try:
                            _reset_for_hosted_rerun(test_execution, call_execution)
                            successful_reruns.append(str(call_execution.id))
                        except Exception as e:
                            failed_reruns.append(
                                {
                                    "call_execution_id": str(call_execution.id),
                                    "error": str(e),
                                }
                            )
                else:
                    # Prepare call executions (DB snapshot + reset) using bulk operations
                    successful_reruns, failed_reruns = (
                        self._prepare_call_executions_for_rerun_bulk(
                            call_executions, rerun_type
                        )
                    )
                dispatch_error_message = None

                # Start Temporal RerunCoordinatorWorkflow for this test execution
                if successful_reruns:
                    attempted_dispatch_count += 1
                    active_workflow_id = None
                    if test_execution.execution_metadata:
                        active_workflow_id = test_execution.execution_metadata.get(
                            "active_rerun_workflow_id"
                        )

                    workspace_id = test_execution.run_test.workspace_id
                    workspace_id_str = str(workspace_id) if workspace_id else ""

                    dispatch_error_message = None
                    try:
                        if is_hosted:
                            workflow_id = _dispatch_hosted_rerun(
                                test_execution, successful_reruns
                            )
                            rerun_result = {
                                "merged": False,
                                "workflow_id": workflow_id,
                            }
                        else:
                            rerun_result = rerun_call_executions(
                                test_execution_id=str(test_execution.id),
                                call_execution_ids=successful_reruns,
                                org_id=str(user_organization.id),
                                workspace_id=workspace_id_str,
                                eval_only=False,
                                active_workflow_id=active_workflow_id,
                            )
                    except Exception as dispatch_error:
                        dispatch_error_message = str(dispatch_error)
                        dispatch_error_count += 1
                        rerun_result = {"merged": False, "workflow_id": None}
                        logger.exception(
                            "test_execution_rerun_dispatch_failed",
                            test_execution_id=str(test_execution.id),
                            call_execution_count=len(successful_reruns),
                            rerun_type=rerun_type,
                            error=dispatch_error_message,
                        )

                    if dispatch_error_message:
                        now = timezone.now()
                        CreateCallExecution.objects.filter(
                            call_execution_id__in=successful_reruns
                        ).delete()
                        CallExecution.objects.filter(id__in=successful_reruns).update(
                            status=CallExecution.CallStatus.FAILED,
                            completed_at=now,
                            ended_at=now,
                            ended_reason=(
                                "Rerun dispatch failed: "
                                f"{dispatch_error_message[:1000]}"
                            ),
                            updated_at=now,
                        )

                    raw_wf_id = rerun_result.get("workflow_id")
                    wf_id = raw_wf_id if isinstance(raw_wf_id, str) else None
                    _record_call_and_eval_dispatch_locked(
                        test_execution.id,
                        dispatch_error_message=dispatch_error_message,
                        workflow_id=wf_id,
                        merged=bool(rerun_result.get("merged")),
                    )

                    merged_info = " (merged)" if rerun_result.get("merged") else ""
                    logger.info(
                        f"Launched RerunCoordinatorWorkflow{merged_info} "
                        f"{rerun_result.get('workflow_id')} for test execution "
                        f"{test_execution.id} ({len(successful_reruns)} calls)"
                    )

                response_successful_reruns = successful_reruns
                response_failed_reruns = failed_reruns
                if dispatch_error_message:
                    response_successful_reruns = []
                    response_failed_reruns = [
                        *failed_reruns,
                        *[
                            {
                                "call_execution_id": call_execution_id,
                                "error": (
                                    f"Async dispatch failed: {dispatch_error_message}"
                                ),
                            }
                            for call_execution_id in successful_reruns
                        ],
                    ]

                overall_success_count += len(response_successful_reruns)
                overall_failure_count += len(response_failed_reruns)

                results.append(
                    {
                        "test_execution_id": str(test_execution.id),
                        "success_count": len(response_successful_reruns),
                        "failure_count": len(response_failed_reruns),
                        "successful_reruns": response_successful_reruns,
                        "failed_reruns": response_failed_reruns,
                        "dispatch_error": dispatch_error_message,
                    }
                )

            if (
                attempted_dispatch_count == 0
                and any_evaluating_conflict
                and not any(r["failed_reruns"] for r in results)
            ):
                return self._gm.custom_error_response(
                    status.HTTP_409_CONFLICT,
                    _EVAL_ONLY_ALREADY_RUNNING_MESSAGE,
                )

            return Response(
                {
                    "message": (
                        f"Bulk test execution rerun prepared; {dispatch_error_count} async dispatches failed and can be retried ({rerun_type})"
                        if dispatch_error_count
                        else _rerun_message(
                            "test execution",
                            rerun_type,
                            started=overall_success_count,
                            refusals=[
                                *(
                                    failed["error"]
                                    for result in results
                                    for failed in result["failed_reruns"]
                                ),
                                *(
                                    result["reason"]
                                    for result in results
                                    if result.get("skipped")
                                ),
                            ],
                        )
                    ),
                    "run_test_id": str(run_test_id),
                    "rerun_type": rerun_type,
                    "total_test_executions": len(results),
                    "results": results,
                    "overall_success_count": overall_success_count,
                    "overall_failure_count": overall_failure_count,
                },
                status=status.HTTP_200_OK,
            )

        except Http404:
            return self._gm.not_found("Run test not found")
        except Exception as e:
            logger.error(f"Error in bulk test execution rerun: {str(e)}")
            traceback.print_exc()
            return self._gm.internal_server_error_response(
                "Failed to rerun test executions"
            )


class RunNewEvalsOnTestExecutionView(APIView):
    """
    API View to run new evaluations on existing test executions
    """

    permission_classes = [IsAuthenticated]

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self._gm = GeneralMethods()

    @validated_request(
        tags=["Run Tests - Eval Configs"],
        operation_summary="Run new evaluations on test executions",
        operation_description=(
            "Runs new evaluations on completed test executions. "
            "Either test_execution_ids or select_all=true must be provided."
        ),
        request_serializer=RunNewEvalsOnTestExecutionSerializer,
        responses={
            200: RunNewEvalsResponseSerializer,
            400: EvalErrorResponseSerializer,
            401: "Unauthorized",
            404: EvalErrorResponseSerializer,
            409: EvalErrorResponseSerializer,
            500: EvalErrorResponseSerializer,
        },
        reject_unknown_fields=True,
    )
    def post(self, request, run_test_id):
        """
        Run new evaluations on multiple test executions
        """
        try:
            # Get the organization of the logged-in user
            user_organization = request_organization(request)

            if not user_organization:
                return self._gm.not_found("Organization not found for the user.")

            # Get the run test
            run_test = get_object_or_404(
                RunTest,
                run_test_workspace_filter(request),
                id=run_test_id,
                organization=user_organization,
                deleted=False,
            )

            select_all = request.validated_data.get("select_all", False)
            test_execution_ids = request.validated_data.get("test_execution_ids", [])
            eval_config_ids = request.validated_data.get("eval_config_ids", [])
            enable_tool_evaluation = request.validated_data.get(
                "enable_tool_evaluation"
            )

            # Get test executions to run evaluations on
            if select_all:
                # Get all test executions for this run test
                test_executions = user_executions().filter(run_test=run_test)
                # If test_execution_ids are provided with select_all, exclude those IDs
                if test_execution_ids:
                    test_executions = test_executions.exclude(id__in=test_execution_ids)
            else:
                # Get specific test executions
                test_executions = user_executions().filter(
                    id__in=test_execution_ids, run_test=run_test
                )

            # Every check and write below reads these ids, so a run started
            # while this request is answered is neither refused for, moved to
            # EVALUATING, nor counted against the claim.
            execution_ids = [
                str(execution_id)
                for execution_id in test_executions.values_list("id", flat=True)
            ]
            if not execution_ids:
                return self._gm.bad_request(
                    "No test executions found to run evaluations on."
                )

            harness_run = is_harness_run_test(run_test.id)
            # The execution turns COMPLETED at the last call's ingest, but
            # teardown later writes the job's end state onto it, which would
            # overwrite EVALUATING mid-grade. Teardown commits the job and the
            # run together, so asking this before the status check means the
            # status read sees whatever teardown wrote.
            try:
                regrade_still_finishing(execution_ids, harness_run=harness_run)
            except RegradeStillFinishing as still_finishing:
                return self._gm.custom_error_response(
                    status.HTTP_409_CONFLICT, str(still_finishing)
                )

            # Read after the job check above, for the teardown reason it gives.
            previous_test_execution_statuses = {
                str(execution_id): execution_status
                for execution_id, execution_status in TestExecution.objects.filter(
                    id__in=execution_ids
                ).values_list("id", "status")
            }
            execution_ids = list(previous_test_execution_statuses)
            if any(
                execution_status != TestExecution.ExecutionStatus.COMPLETED
                for execution_status in previous_test_execution_statuses.values()
            ):
                return self._gm.bad_request(
                    "Only test executions with COMPLETED status can have new evaluations run on them."
                )

            # Validate eval configs exist and belong to the same run test.
            # The service checks this again; both answer with this sentence.
            eval_config_not_found = (
                "One or more eval configs not found or do not belong to this run test."
            )
            eval_configs = SimulateEvalConfig.objects.filter(
                id__in=eval_config_ids, run_test=run_test
            )

            if eval_configs.count() != len(eval_config_ids):
                return self._gm.bad_request(eval_config_not_found)

            from simulate.services.hosted_harness import HostedHarnessError

            try:
                call_execution_count = regrade_run_evals(
                    run_test,
                    execution_ids,
                    previous_test_execution_statuses,
                    eval_config_ids,
                    harness_run=harness_run,
                    enable_tool_evaluation=enable_tool_evaluation,
                    replaced_by=request.user,
                    artifact_level=(
                        harness_artifact_level(run_test.id) if harness_run else None
                    ),
                )
            except RegradeEvalNotFound:
                return self._gm.bad_request(eval_config_not_found)
            except (
                RegradeRefused,
                RegradeNoCompletedCall,
                EvalSelectionRefused,
            ) as refused:
                return self._gm.bad_request(str(refused))
            except RegradeNoCalls:
                return self._gm.bad_request(
                    "No call executions found in the selected test executions."
                )
            except RegradeAlreadyRunning:
                return self._gm.custom_error_response(
                    status.HTTP_409_CONFLICT,
                    "Grading is already running on this run.",
                )
            except HostedHarnessError as exc:
                return Response(exc.as_dict(), status=exc.status_code)
            except RegradeDispatchFailed as dispatch_failed:
                # The runs and calls are back as they were, so the page can
                # offer a retry instead of an error.
                call_execution_count = dispatch_failed.call_execution_count
                dispatched = False
                message = (
                    "New evaluations may not have started; async dispatch failed "
                    "and can be retried."
                )
            else:
                dispatched = True
                message = (
                    "New evaluations dispatched successfully. "
                    "Individual tasks will run in parallel."
                )

            return Response(
                RunNewEvalsResponseSerializer(
                    {
                        "message": message,
                        "run_test_id": str(run_test_id),
                        "call_execution_count": call_execution_count,
                        "dispatched": dispatched,
                    }
                ).data,
                status=status.HTTP_200_OK,
            )

        except Http404:
            return self._gm.not_found("Run test not found")
        except Exception as e:
            logger.error(f"Error running new evaluations on test executions: {str(e)}")
            traceback.print_exc()
            return self._gm.internal_server_error_response(
                f"Failed to run new evaluations on test executions: {str(e)}"
            )


def add_trace_details_to_call_executions(call_executions, project_id):
    """Add trace details to call executions within ``project_id``."""
    if not project_id or not str(project_id).strip():
        raise ValueError("project_id is required")

    call_executions_dict = {}
    call_execution_ids = []

    for call_execution in call_executions:
        if call_execution.get("id", None):
            call_execution_ids.append(str(call_execution.get("id")))
            call_executions_dict[str(call_execution.get("id"))] = call_execution

    # ObservationSpan.eval_attributes is a *flat* JSON dict. The call execution id is stored under a dotted key:
    # "fi.simulator.call_execution_id" (snake_case; FE sees camelCase due to middleware).
    #
    # The PG GIN that previously backed this lookup
    # (``tracer_obse_eval_attr_gin``) was dropped in migration 0074. The
    # equivalent containment check now goes to ClickHouse, which has the
    # same data and is much cheaper for this access pattern.
    spans_by_call_exec = spans_by_eval_attribute_call_execution_ids(
        str(project_id), call_execution_ids
    )

    # Collect trace IDs and build trace_details
    trace_ids = set()
    trace_details_map = {}

    for call_exec_id, spans in spans_by_call_exec.items():
        if not spans or call_exec_id not in call_executions_dict:
            continue
        # Use the first span returned for each call_execution_id (the
        # original PG version also took whichever row came first).
        span = spans[0]
        try:
            eval_attrs = (
                json.loads(span["eval_attributes"])
                if span.get("eval_attributes")
                else {}
            )
        except (TypeError, ValueError):
            eval_attrs = {}
        trace_id_str = span["trace_id"]
        trace_ids.add(trace_id_str)
        trace_details_map[call_exec_id] = {
            "trace_id": trace_id_str,
            "parent_span_id": span["id"],
            "attributes": eval_attrs,
            "_trace_id_uuid": trace_id_str,  # Keep for mapping below
        }

    # Bulk fetch session IDs for all traces
    if trace_ids:
        trace_to_session = {}
        traces_with_sessions = Trace.objects.filter(
            id__in=trace_ids,
            project_id=project_id,
            session__isnull=False,
        ).values_list("id", "session_id")

        for trace_id, session_id in traces_with_sessions:
            # ``trace_id`` is a UUID from PG; the CH lookup gave us strings.
            # Key on str to match what's stored in ``_trace_id_uuid`` below.
            trace_to_session[str(trace_id)] = str(session_id)

        # Add sessions to trace_details (as list for consistency with serializer format)
        for _call_exec_id, trace_details in trace_details_map.items():
            trace_id_uuid = trace_details["_trace_id_uuid"]
            if trace_id_uuid in trace_to_session:
                trace_details["simulated_sessions"] = [trace_to_session[trace_id_uuid]]
            else:
                trace_details["simulated_sessions"] = []
            # Remove temporary UUID key
            del trace_details["_trace_id_uuid"]
    else:
        # No trace_ids found, ensure all trace_details have sessions key
        for trace_details in trace_details_map.values():
            trace_details["simulated_sessions"] = []
            del trace_details["_trace_id_uuid"]

    # Add trace_details to call_executions_dict
    for call_exec_id, trace_details in trace_details_map.items():
        call_executions_dict[call_exec_id]["trace_details"] = trace_details

    # Add dataset session_id (from Row.metadata) to grouped/flattened call executions.
    # We only do one Row query for the whole page to avoid N+1.
    row_ids = set()
    for call_execution in call_executions_dict.values():
        call_metadata = call_execution.get("call_metadata") or {}
        row_id = call_execution.get("row_id") or call_metadata.get("row_id")
        if row_id:
            row_ids.add(str(row_id))

    row_session_id_map = {}
    if row_ids:
        for row_id, metadata in Row.all_objects.filter(id__in=row_ids).values_list(
            "id", "metadata"
        ):
            if isinstance(metadata, dict) and "session_id" in metadata:
                row_session_id_map[str(row_id)] = metadata.get("session_id")

    for call_execution in call_executions_dict.values():
        call_metadata = call_execution.get("call_metadata") or {}
        row_id = call_execution.get("row_id") or call_metadata.get("row_id")
        call_execution["session_id"] = (
            row_session_id_map.get(str(row_id)) if row_id else None
        )

    return list(call_executions_dict.values())
