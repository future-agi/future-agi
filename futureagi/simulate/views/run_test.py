import copy
import csv
import json
import math
import os
import re
import traceback
from contextlib import ExitStack, contextmanager, nullcontext
from datetime import timedelta
from functools import wraps
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlencode

import structlog
from django.db import DatabaseError, connection, models, transaction
from django.db.models import Avg, Count, Max, OuterRef, Prefetch, Q, Subquery
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from drf_yasg import openapi
from drf_yasg.utils import swagger_auto_schema
from rest_framework import status
from rest_framework.exceptions import APIException, NotFound
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.authentication import viewer_denied
from common.utils.page_limits import enforce_page_size, page_bounds
from model_hub.models.api_key import ApiKey
from model_hub.models.develop_dataset import Column, KnowledgeBaseFile, Row
from model_hub.models.evals_metric import EvalTemplate
from model_hub.models.run_prompt import PromptVersion
from model_hub.utils.function_eval_params import (
    normalize_eval_runtime_config,
    params_with_defaults_for_response,
)
from model_hub.utils.scoring import (
    ChoiceScoreOverrideError,
    validate_choice_score_override,
)
from simulate.models import (
    AgentDefinition,
    CallExecution,
    CallLogEntry,
    ChatMessageModel,
    RunTest,
    Scenarios,
    SimulateEvalConfig,
    SimulatorAgent,
    TestExecution,
)
from simulate.models.agent_version import AgentVersion
from simulate.models.chat_simulator import SDKPromptChatSend
from simulate.models.run_test import CreateCallExecution
from simulate.models.scenario_graph import ScenarioGraph
from simulate.models.test_execution import (
    CallExecutionSnapshot,
    EvalExplanationSummaryStatus,
)
from simulate.selectors.debug_failures import (
    connected_call_count,
    failing_call_count,
    has_debug_failures_analysis,
)
from simulate.selectors.run_resume import unfinished_summaries
from simulate.selectors.runs import (
    planned_scenario_count,
    run_agent_version,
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
    TestExecutionListPageSerializer,
    TestExecutionListQuerySerializer,
    TestExecutionRerunResponseSerializer,
    TestExecutionRerunSerializer,
    TestExecutionSerializer,
    TestExecutionStatusSerializer,
)
from simulate.services.agent_definition import resolve_api_key_for_version
from simulate.services.call_rerun import clear_call_for_rerun
from simulate.services.chat_sim import CHAT_COULD_NOT_START, CHAT_STOPPED
from simulate.services.eval_config_edit import (
    EvalConfigEditRefused,
    resolve_eval_groups,
    unknown_eval_group_ids,
    update_eval_config,
    visible_eval_template_query,
)
from simulate.services.harness_cancel import stop_summaries
from simulate.services.harness_evals import (
    EvalSelectionRefused,
    effective_simulation_mapping,
    harness_artifact_level,
    is_harness_run_test,
    is_regrading_a_finished_harness_run,
    require_recording_if_mapped,
    runnable_eval_config_ids,
    with_hosted_call_context,
)
from simulate.services.harness_run_evals import stamp_eval_queued
from simulate.services.harness_versioning.read import run_version_labels
from simulate.services.harness_workers import attempt_end
from simulate.services.regrade_snapshot import (
    GRADING_SNAPSHOT_KEY,
    build_grading_snapshot,
)
from simulate.models import HostedHarnessJob
from simulate.services.call_provider import (
    call_agent_provider_expression,
    execution_agent_provider,
)
from simulate.services.call_rerun import (
    closed_attempt_metadata,
    eval_snapshot,
    kept_on_eval_rerun,
)
from simulate.services.run_outcome import (
    hosted_receipt_outcomes,
    outcome_fields,
    receipt_outcome_counts,
)
from simulate.services.run_reliability_v3 import scenario_summaries, trial_passes
from simulate.services.run_results_v3_scoring import live_eval_specs_by_run_test
from simulate.services.scoring_status import (
    summary_job_alive,
    summary_status_as_read,
)
from simulate.services.run_regrade import (
    RegradeAlreadyRunning,
    RegradeDispatchFailed,
    RegradeEvalNotFound,
    RegradeNoCalls,
    RegradeNoCompletedCall,
    RegradeRefused,
    RegradeStillFinishing,
    regrade_run_evals,
    regrade_still_finishing,
)
from simulate.services.run_results_v3_queries import run_outcome_summaries
from simulate.services.test_executor import (
    CALL_COULD_NOT_START,
    CALL_STOPPED,
    PROMPT_CHAT_CLAIM_KEY,
    PROMPT_CHAT_LEGACY_KEY,
    PROMPT_CHAT_TERMINAL_KEY,
    PROMPT_CHAT_USAGE_RUN_KEY,
    SAVED_ROWS_NONE_LEFT,
    USAGE_CHECK_FAILED,
    VOICE_PROVIDER_KEY_MISSING,
    PromptChatUsage,
    TestExecutor,
    VoiceProviderKeyMissing,
    _run_simulate_evaluations_task,
    build_eval_configs_map,
    preserve_unjournaled_prompt_chat,
    run_new_evals_on_call_executions_task,
)
from simulate.tasks.eval_summary_tasks import run_eval_summary_task
from simulate.utils.agent_optimiser import (
    analysis_on_its_way,
    create_optimiser_run_for_test_execution,
    dispatch_optimiser_run,
    get_latest_optimiser_result,
    get_or_create_optimiser_for_test_execution,
)
from simulate.utils.baseline import resolve_baseline_id
from simulate.utils.ended_reason import (
    EndedReasonSource,
    end_calls_with_reason,
    recorded_ended_reason_source,
    set_ended_reason,
)
from simulate.utils.eval_summary import (
    _build_template_statistics,
    _calculate_final_template_summaries,
    _get_completed_call_executions,
    _get_eval_configs_with_template,
    iter_live_eval_outputs,
)
from simulate.utils.owned_relations import (
    owned_active_graph_map,
    owned_call_scenario_map,
    owned_scenario_graphs,
    owned_scenarios,
    owned_scenarios_with_active_graph,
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
from simulate.utils.scenario_ownership import scenarios_not_in_run_test_errors
from simulate.utils.scenario_rows import org_cells, org_columns, org_rows
from simulate.utils.sql_query import (
    get_combined_call_executions_and_snapshots_count_query,
    get_combined_call_executions_and_snapshots_query,
    get_kpi_eval_metrics_query,
    get_kpi_metrics_query,
)
from simulate.utils.test_execution import (
    DEFAULT_CHAT_SIM_COL,
    DEFAULT_VOICE_SIM_COL,
    LEGACY_SIM_COLUMN_ID_MAP,
)
from simulate.utils.test_execution_utils import (
    TestExecutionUtils,
    build_eval_column,
    reconcile_eval_column_order,
    reconcile_scenario_column_order,
)
from simulate.utils.verdicts import is_pending_placeholder, pending_placeholder
from simulate.views.scoping import run_test_workspace_filter
from tfc.ee_gates import strip_turing_from_config_options
from tfc.settings import settings as app_settings
from tfc.settings.settings import VAPI_INDIAN_PHONE_NUMBER_ID
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_serializers import (
    ApiTextErrorResponseSerializer,
    EmptyRequestSerializer,
)
from tfc.utils.error_codes import get_error_message
from tfc.utils.general_methods import GeneralMethods
from tfc.utils.pagination import ExtendedPageNumberPagination
from tfc.utils.tenant_scope import workspace_scope_q
from tracer.models.replay_session import ReplaySession, ReplaySessionStep
from tracer.models.trace import Trace
from tracer.services.clickhouse.read_budget import ReadDeadline, ReadDeadlineExceeded
from tracer.services.clickhouse.span_attribute_lookups import (
    spans_by_eval_attribute_call_execution_ids,
)
from tracer.services.simulation_investigation import (
    SimulationInvestigationConflict,
    debug_failures_refusal,
)

logger = structlog.get_logger(__name__)
_gm = GeneralMethods()

# What a call shows as the reason it ended when its rerun could not be
# handed to the workers. The error itself goes to the server log.
RERUN_DISPATCH_FAILED = "Rerun dispatch failed. Re-run it."

# Our sentences for why a call failed. A call that shows one, recorded for that
# text, keeps it when the client then reports the call failed.
FAILURE_REASONS_KEPT = frozenset(
    {
        CALL_COULD_NOT_START,
        CALL_STOPPED,
        CHAT_COULD_NOT_START,
        CHAT_STOPPED,
        USAGE_CHECK_FAILED,
    }
)

_RUN_TEST_LIST_WALL_MS = app_settings.INTERACTIVE_ANALYTICS_DEFAULT_WALL_MS
_RUN_TEST_READ_MAX_RESPONSE_UNITS = (
    app_settings.INTERACTIVE_READ_DEFAULT_MAX_RESPONSE_UNITS
)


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


def _scope_run_test_agent_roots(queryset):
    """Keep nullable agent roots inside each run's own exact tenant in SQL.

    A direct pin is independent of the reverse versions Prefetch. Reject mixed
    roots before select_related can hydrate them, including on prompt routes.
    Historical same-tenant soft-deleted components remain readable.
    """
    for relation in ("agent_definition", "agent_version"):
        queryset = queryset.filter(
            Q(**{f"{relation}__isnull": True})
            | (
                Q(**{f"{relation}__organization_id": models.F("organization_id")})
                & (
                    Q(**{f"{relation}__workspace_id": models.F("workspace_id")})
                    | Q(
                        **{
                            f"{relation}__workspace__isnull": True,
                            "workspace__isnull": True,
                        }
                    )
                )
            )
        )
    return queryset


def _run_test_read_queryset(queryset):
    """Attach every relation used by ``RunTestSerializer`` in bounded batches.

    The nested scenario serializer otherwise performs a row count, column
    lookup, and active-graph lookup for every scenario.  The nested agent
    serializer also asks for active/latest versions repeatedly.  A list page
    or one wide detail row must not turn those helpers into an N+1 request.
    Internal assembly only: _prompt_simulation_read_queryset scopes the root
    and replaces the scenario Prefetch with the same exact tenant scope before
    evaluation. Public routes must use _request_run_test_queryset instead.
    """

    queryset = with_owned_run_relation(
        _scope_run_test_agent_roots(queryset), "simulator_agent"
    )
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
                queryset=ScenarioGraph.objects.filter(
                    # The parent scenario Prefetch is scoped to the same exact
                    # tenant as the run by _prompt_simulation_read_queryset.
                    # Another run's ownership of a scenario is never authority.
                    is_active=True,
                    deleted=False,
                    organization_id=models.F("scenario__organization_id"),
                ).order_by("-created_at"),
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
    # Floor for every caller of this shared helper, prompt_simulation's reload
    # included: never hydrate a version whose tenant differs from its parent
    # definition. Public routes replace it with the caller's exact tenant
    # (_scope_agent_version_prefetch); the definition FK alone is not ownership.
    version_queryset = (
        AgentVersion.objects.filter(
            Q(workspace_id=models.F("agent_definition__workspace_id"))
            | Q(workspace__isnull=True, agent_definition__workspace__isnull=True),
            organization_id=models.F("agent_definition__organization_id"),
            deleted=False,
        )
        .select_related("credentials")
        .order_by("-version_number")
    )
    eval_config_queryset = SimulateEvalConfig.objects.select_related(
        "eval_group", "eval_template"
    )
    return (
        queryset.select_related(
            "agent_definition",
            "agent_version",
            "agent_version__credentials",
            "prompt_template",
            "prompt_version",
        )
        .annotate(
            _prompt_version_organization_id=models.F(
                "prompt_version__original_template__organization_id"
            ),
            _prompt_version_workspace_id=models.F(
                "prompt_version__original_template__workspace_id"
            ),
        )
        .prefetch_related(
            Prefetch("scenarios", queryset=scenario_queryset),
            Prefetch("simulate_eval_configs", queryset=eval_config_queryset),
            Prefetch(
                "agent_definition__versions",
                queryset=version_queryset,
                to_attr="_prefetched_versions",
            ),
        )
    )


def _scoped_agent_versions(organization, workspace):
    """Versions inside the caller's exact tenant, newest first.

    A mixed-FK child linked to a local definition may belong to another
    organization or workspace, so the definition FK alone is never ownership.
    """
    return AgentVersion.no_workspace_objects.filter(
        organization=organization,
        workspace=workspace,
        deleted=False,
    ).order_by("-version_number")


def _scope_agent_version_prefetch(queryset, organization, workspace):
    """Replace the shared versions Prefetch with one exact-tenant batched query."""
    lookups = [
        Prefetch(
            lookup.prefetch_through,
            queryset=_scoped_agent_versions(organization, workspace).select_related(
                "credentials"
            ),
            to_attr=lookup.to_attr,
        )
        if isinstance(lookup, Prefetch)
        and lookup.prefetch_through == "agent_definition__versions"
        else lookup
        for lookup in queryset._prefetch_related_lookups
    ]
    return queryset.prefetch_related(None).prefetch_related(*lookups)


def _request_run_test_queryset(queryset, request, *, related=True, read=False):
    """Use one authorized, materialized workspace for the run and its relations.

    The run itself is always in the request workspace exactly. With ``read``
    (GET only), its prompt template and its selected version's template are
    resolved by the shared workspace rule, so a prompt simulation whose template
    was saved before workspaces opens from the default workspace. Their
    organization stays bound, and writes keep the exact workspace.
    """
    # Imported at call time: prompt_simulation also uses the shared read helper.
    from simulate.views.prompt_simulation import (
        _prompt_simulation_read_queryset,
        _prompt_simulation_workspace,
        _prompt_template_scope_q,
    )

    organization = getattr(request, "organization", None) or request.user.organization
    workspace = _prompt_simulation_workspace(request)
    queryset = queryset.filter(
        organization=organization,
        workspace=workspace,
        deleted=False,
    )
    # Tenant keys only on the run's own relations: a same-tenant historical
    # component soft-deleted later must not hide or lock its run (the serializer
    # nulls a deleted agent). New selections still require deleted=False.
    for relation in (
        "agent_definition",
        "agent_version",
        "simulator_agent",
    ):
        queryset = queryset.filter(
            Q(**{f"{relation}__isnull": True})
            | Q(
                **{
                    f"{relation}__organization": organization,
                    f"{relation}__workspace": workspace,
                }
            )
        )
    for relation, field in (
        ("prompt_template", "prompt_template"),
        ("prompt_version", "prompt_version__original_template"),
    ):
        queryset = queryset.filter(
            Q(**{f"{relation}__isnull": True})
            | _prompt_template_scope_q(field, organization, workspace, shared_rule=read)
        )
    if not related:
        return queryset
    return _scope_agent_version_prefetch(
        _prompt_simulation_read_queryset(
            queryset, organization, workspace, shared_template_rule=read
        ),
        organization,
        workspace,
    )


def _run_test_response_data(run_test, *, request):
    """No public write may reload relations without the caller's tenant scope."""
    return RunTestSerializer(
        get_object_or_404(
            _request_run_test_queryset(RunTest.no_workspace_objects, request),
            id=run_test.id,
        ),
        context={"request": request},
    ).data


def _visible_run_test_scenarios(ids, organization, workspace):
    from simulate.views.prompt_simulation import _scope_prompt_scenario_queryset

    scenarios = list(
        _scope_prompt_scenario_queryset(
            Scenarios.no_workspace_objects.filter(id__in=ids),
            organization,
            workspace,
        )
    )
    if {str(scenario.pk) for scenario in scenarios} != {str(pk) for pk in ids}:
        raise Http404("Run test not found")
    return scenarios


def _request_run_test_summary_queryset(request):
    """Resolve authority before constructing roots, pagination or prefetches."""
    from simulate.views.prompt_simulation import _prompt_simulation_workspace

    organization = getattr(request, "organization", None) or request.user.organization
    workspace = _prompt_simulation_workspace(request)
    return _run_test_summary_queryset(
        RunTest.no_workspace_objects.all(),
        organization_id=organization.pk,
        workspace_id=workspace.pk,
    )


def _run_test_summary_queryset(queryset, *, organization_id, workspace_id):
    """Load caller-owned list cards, keeping mixed nullable agents as NULL."""
    queryset = queryset.filter(
        organization_id=organization_id, workspace_id=workspace_id, deleted=False
    )
    row_count_subquery = (
        Row.objects.filter(dataset=OuterRef("dataset"), deleted=False)
        .values("dataset")
        .annotate(count=Count("id"))
        .values("count")
    )
    scenario_queryset = (
        owned_scenarios(organization_id=organization_id, workspace_id=workspace_id)
        .filter(deleted=False)
        .annotate(_dataset_row_count=Subquery(row_count_subquery))
        .only(
            "id",
            "name",
            "description",
            "scenario_type",
            "dataset_id",
        )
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
    return (
        with_owned_run_relation(
            queryset,
            "agent_definition",
            fields=RunTestListAgentSerializer.Meta.fields,
        )
        .only(
            "id",
            "name",
            "source_type",
            "agent_definition_id",
            "created_at",
        )
        .prefetch_related(
            Prefetch("scenarios", queryset=scenario_queryset),
            Prefetch("simulate_eval_configs", queryset=eval_config_queryset),
        )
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


def _empty_call_log_summary(reason: str) -> dict:
    return {
        "total_entries": 0,
        "level_counts": {},
        "category_counts": {},
        "last_logged_at": None,
        "skipped_reason": reason,
    }


def _skipped_dataset_row_count(execution_metadata) -> int:
    """How many saved dataset rows a run skipped when it started, else 0."""
    count = (execution_metadata or {}).get("skipped_dataset_row_count")
    if isinstance(count, bool) or not isinstance(count, int) or count < 0:
        return 0
    return count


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


class RunTestListView(APIView):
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
        - summary: return the bounded list-card representation
        """
        try:
            # Get the organization of the logged-in user
            user_organization = (
                getattr(request, "organization", None) or request.user.organization
            )

            if not user_organization:
                return self.gm.not_found("Organization not found for the user.")

            query_data = request.validated_query_data
            search_query = query_data.get("search", "").strip()
            simulation_type = query_data.get("simulation_type", "").strip()
            prompt_template_id = query_data.get("prompt_template_id")
            summary = query_data.get("summary", False)

            # Filter run tests by organization (only non-deleted)
            # Prefetch simulate_eval_configs to avoid N+1 in serializer's to_representation
            # Prefetch agent_definition__versions for latest_version lookup (ordered by version_number desc)
            run_tests = RunTest.objects.filter(
                organization=user_organization,
                deleted=False,
            )
            run_tests = (
                _request_run_test_summary_queryset(request)
                if summary
                else _request_run_test_queryset(run_tests, request)
            )

            # Apply simulation_type filter using RunTest.SourceTypes enum
            if simulation_type == RunTest.SourceTypes.PROMPT:
                run_tests = run_tests.filter(source_type=RunTest.SourceTypes.PROMPT)
                # Filter by prompt_template_id if provided
                if prompt_template_id:
                    run_tests = run_tests.filter(prompt_template_id=prompt_template_id)
            elif simulation_type == RunTest.SourceTypes.AGENT_DEFINITION:
                run_tests = run_tests.filter(
                    source_type=RunTest.SourceTypes.AGENT_DEFINITION
                )

            # Apply search filter if search query is provided
            if search_query:
                # Create case-insensitive regex pattern for search
                pattern = rf"(?i){re.escape(search_query)}"
                run_tests = run_tests.filter(
                    models.Q(name__regex=pattern)
                    | models.Q(
                        **{
                            (
                                "_owned_agent_definition__agent_name__regex"
                                if summary
                                else "agent_definition__agent_name__regex"
                            ): pattern
                        }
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
        except APIException:
            raise
        except Exception as e:
            return self.gm.internal_server_error_response(
                f"Failed to retrieve run tests: {str(e)}"
            )


class CreateRunTestView(APIView):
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
            user_organization = (
                getattr(request, "organization", None) or request.user.organization
            )

            if not user_organization:
                return self.gm.not_found("Organization not found for the user.")

            # Resolve the agent definition (and the version the new run test
            # will be pinned to, if one was requested) up-front so we can gate
            # on the pinned agent_type. Only voice simulations are
            # entitlement-gated; chat (text) simulations are available on
            # every plan.
            from simulate.views.prompt_simulation import _prompt_simulation_workspace

            workspace = _prompt_simulation_workspace(request)
            agent_definition = get_object_or_404(
                AgentDefinition.no_workspace_objects,
                id=validated_data["agent_definition_id"],
                organization=user_organization,
                workspace=workspace,
                deleted=False,
            )
            agent_version = validated_data.get("agent_version")
            if agent_version:
                # Pin only a version that belongs to the selected definition —
                # a same-org version from another agent would let a text agent's
                # snapshot answer the voice gate and hand the run a foreign
                # snapshot/credentials.
                try:
                    agent_version = AgentVersion.no_workspace_objects.get(
                        id=agent_version,
                        deleted=False,
                        organization=user_organization,
                        workspace=workspace,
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
                    workspace=workspace,
                    enable_tool_evaluation=validated_data.get(
                        "enable_tool_evaluation", False
                    ),
                )

                # Add scenarios
                scenarios = _visible_run_test_scenarios(
                    validated_data["scenario_ids"],
                    user_organization,
                    workspace,
                )
                run_test.scenarios.set(scenarios)

                # Handle evaluations - create SimulateEvalConfig instances
                evaluations_config = validated_data.get("evaluations_config", [])
                eval_config_ids = validated_data.get("eval_config_ids", [])

                # Create SimulateEvalConfig instances from evaluations_config
                if evaluations_config:
                    for eval_config_data in evaluations_config:
                        # Get EvalTemplate by ID if template_id is provided (converted from templateId by middleware)
                        template_id = eval_config_data.get("template_id")
                        group_id = eval_config_data.get("eval_group")
                        eval_group = eval_groups[str(group_id)] if group_id else None

                        if template_id:
                            try:
                                eval_template = EvalTemplate.no_workspace_objects.get(
                                    Q(organization=user_organization)
                                    | Q(organization__isnull=True),
                                    id=template_id,
                                )

                                runtime_config = normalize_eval_runtime_config(
                                    eval_template.config,
                                    eval_config_data.get("config", {}),
                                )
                                validate_choice_score_override(
                                    eval_template, runtime_config
                                )

                                knowledge_base = None
                                kb_id = eval_config_data.get("kb_id")
                                if kb_id is not None:
                                    knowledge_base = get_object_or_404(
                                        KnowledgeBaseFile.no_workspace_objects,
                                        workspace_scope_q(workspace),
                                        id=kb_id,
                                        organization=user_organization,
                                    )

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
                                    kb_id=knowledge_base,
                                    eval_group=(
                                        eval_groups[str(eval_config_data["eval_group"])]
                                        if eval_config_data.get("eval_group")
                                        else None
                                    ),
                                )
                            except EvalTemplate.DoesNotExist:
                                # Skip if template doesn't exist
                                continue

                # Add existing evaluation configs if provided
                if eval_config_ids:
                    SimulateEvalConfig.objects.filter(
                        id__in=eval_config_ids, run_test__organization=user_organization
                    )

                replay_session_id = validated_data.get("replay_session_id")
                if replay_session_id:
                    replay_session = ReplaySession.no_workspace_objects.get(
                        id=replay_session_id,
                        project__organization=user_organization,
                        project__workspace=workspace,
                        project__deleted=False,
                        deleted=False,
                    )
                    replay_session.current_step = ReplaySessionStep.COMPLETED
                    replay_session.run_test = run_test
                    replay_session.save(
                        update_fields=["current_step", "run_test", "updated_at"]
                    )

                # Serialize and return the created run test
                return Response(
                    _run_test_response_data(run_test, request=request),
                    status=status.HTTP_201_CREATED,
                )
        except (Http404, RunTest.DoesNotExist):
            return self.gm.not_found("Run test not found")
        except APIException:
            raise
        except ReplaySession.DoesNotExist:
            return self.gm.not_found(get_error_message("REPLAY_SESSION_NOT_FOUND"))
        except ChoiceScoreOverrideError as e:
            # Refused before any write commits (the run test is rolled back).
            return self.gm.bad_request(str(e))

        except Exception as e:
            return self.gm.internal_server_error_response(
                f"Failed to create run test: {str(e)}"
            )


class RunTestDetailView(APIView):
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
            run_test = get_object_or_404(
                _request_run_test_queryset(
                    RunTest.no_workspace_objects, request, read=True
                ),
                id=run_test_id,
            )

            serializer = RunTestSerializer(run_test, context={"request": request})
            return Response(serializer.data, status=status.HTTP_200_OK)

        except (Http404, RunTest.DoesNotExist):
            return self.gm.not_found("Run test not found")
        except APIException:
            raise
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
            500: RunTestErrorResponseSerializer,
        },
        reject_unknown_fields=True,
        partial_request_validation=True,
    )
    def patch(self, request, run_test_id, *args, **kwargs):
        """Update a specific RunTest"""
        try:
            user_organization = (
                getattr(request, "organization", None) or request.user.organization
            )

            run_test = get_object_or_404(
                _request_run_test_queryset(RunTest.no_workspace_objects, request),
                id=run_test_id,
            )

            validated_data = request.validated_data

            # Update fields if provided
            with transaction.atomic():
                if "name" in validated_data:
                    run_test.name = validated_data["name"]

                if "description" in validated_data:
                    run_test.description = validated_data["description"]

                if "agent_definition_id" in validated_data:
                    agent_definition = get_object_or_404(
                        AgentDefinition.no_workspace_objects,
                        id=validated_data["agent_definition_id"],
                        organization=user_organization,
                        workspace=request.workspace,
                        deleted=False,
                    )
                    run_test.agent_definition = agent_definition

                if "simulator_agent_id" in validated_data:
                    simulator_agent = get_object_or_404(
                        SimulatorAgent.no_workspace_objects,
                        id=validated_data["simulator_agent_id"],
                        organization=user_organization,
                        workspace=request.workspace,
                        deleted=False,
                    )
                    run_test.simulator_agent = simulator_agent

                if "dataset_row_ids" in validated_data:
                    run_test.dataset_row_ids = validated_data["dataset_row_ids"]

                if "eval_config_ids" in validated_data:
                    eval_configs = list(
                        SimulateEvalConfig.no_workspace_objects.filter(
                            id__in=validated_data["eval_config_ids"],
                            run_test__organization=user_organization,
                            run_test__workspace=request.workspace,
                            run_test__deleted=False,
                            deleted=False,
                        )
                    )
                    if {str(config.pk) for config in eval_configs} != {
                        str(pk) for pk in validated_data["eval_config_ids"]
                    }:
                        raise Http404("Run test not found")
                    # Update the run_test field for existing eval configs
                    for eval_config in eval_configs:
                        eval_config.run_test = run_test
                        eval_config.save()

                if "scenario_ids" in validated_data:
                    scenarios = _visible_run_test_scenarios(
                        validated_data["scenario_ids"],
                        user_organization,
                        request.workspace,
                    )
                    run_test.scenarios.set(scenarios)

                run_test.save()

                # Serialize and return the updated run test
                return Response(
                    _run_test_response_data(run_test, request=request),
                    status=status.HTTP_200_OK,
                )

        except (Http404, RunTest.DoesNotExist):
            return self.gm.not_found("Run test not found")
        except APIException:
            raise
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
            user_organization = (
                getattr(request, "organization", None) or request.user.organization
            )

            run_test = get_object_or_404(
                RunTest, id=run_test_id, organization=user_organization, deleted=False
            )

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


def _execute_serializer_context(request, run_test_id):
    """Who is executing, and which run test: what ExecuteRunTestSerializer needs
    to check that every requested scenario is the run test's own (T6 #7e)."""
    return {"request": request, "run_test_id": run_test_id}


class RunTestExecutionView(APIView):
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
            404: RunTestErrorResponseSerializer,
            422: RunLimitRefusalSerializer,
            500: RunTestErrorResponseSerializer,
            503: RunTestErrorResponseSerializer,
        },
        reject_unknown_fields=True,
        serializer_context=_execute_serializer_context,
    )
    def post(self, request, run_test_id, *args, **kwargs):
        """Execute a test run"""
        try:
            # Get the organization of the logged-in user
            user_organization = (
                getattr(request, "organization", None) or request.user.organization
            )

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

            # Only a run that calls a voice agent builds the voice services.
            # A prompt simulation and a chat agent's run are chats.
            needs_voice_service = False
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
                needs_voice_service = (
                    run_test.source_type != RunTest.SourceTypes.PROMPT
                    and agent_type != AgentDefinition.AgentTypeChoices.TEXT
                )

            # Get parameters from the runtime-validated request contract.
            scenario_ids = request.validated_data.get("scenario_ids", [])
            simulator_id = request.validated_data.get("simulator_id", None)
            requested_max_credits = request.validated_data.get("max_credits")
            # select_all = request.data.get("select_all", False)

            # Get all available scenario IDs for this run test
            run_test_scenario_ids = list(
                run_test.scenarios.filter(deleted=False).values_list("id", flat=True)
            )

            if scenario_ids:
                # ExecuteRunTestSerializer already refused any id that is not
                # one of this run test's own scenarios (T6 #7e). Check again
                # against the run test loaded here, with the same answer, so
                # nothing outside it can reach an execution even if the two
                # lookups ever disagree.
                attached = {str(scenario_id) for scenario_id in run_test_scenario_ids}
                if not {str(scenario_id) for scenario_id in scenario_ids} <= attached:
                    return self.gm.bad_request(scenarios_not_in_run_test_errors())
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
                        "execution_id": str(repository_execution.id),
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
                            "Run credit limits are not enforced on this execution path.",
                            status_code=422,
                        ).as_dict(),
                        status=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    )
                resolved_max_credits = None

            # A prompt simulation is a chat whatever the Temporal setting: its
            # calls are queued for the prompt chat dispatcher, as the prompt
            # simulation endpoint queues them, with no voice services built.
            if run_test.source_type == RunTest.SourceTypes.PROMPT:
                result = TestExecutor(initialize_voice_service=False).execute_test(
                    run_test_id=str(run_test.id),
                    user_id=str(request.user.id),
                    scenario_ids=final_scenario_ids,
                    simulator_id=simulator_id,
                )
            # Route to the hosted runner (released SDK) when enabled and the run
            # is eligible; otherwise fall through to the native Temporal/Celery
            # paths. Default off — existing flows are unaffected.
            elif getattr(
                app_settings, "HOSTED_RUNNER_ENABLED", False
            ) and self._hosted_runner_eligible(run_test):
                result = self._execute_with_hosted_runner(
                    run_test=run_test,
                    scenario_ids=final_scenario_ids,
                    simulator_id=simulator_id,
                )
            # Check if Temporal test execution is enabled
            elif getattr(app_settings, "TEMPORAL_TEST_EXECUTION_ENABLED", False):
                result = self._execute_with_temporal(
                    run_test=run_test,
                    scenario_ids=final_scenario_ids,
                    simulator_id=simulator_id,
                    max_credits=resolved_max_credits,
                    track_run_budget=enforces_run_limit,
                )
            else:
                # Execute the test using the legacy test executor (Celery).
                # A voice run on an install with no Vapi API key is refused
                # with a sentence that names the missing key.
                try:
                    test_executor = TestExecutor(
                        initialize_voice_service=needs_voice_service
                    )
                except VoiceProviderKeyMissing:
                    return self.gm.bad_request(VOICE_PROVIDER_KEY_MISSING)
                result = test_executor.execute_test(
                    run_test_id=str(run_test.id),
                    user_id=str(request.user.id),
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
            # Only these fixed legacy executor refusals are client errors.
            # Never forward arbitrary result['error'] (the legacy executor can
            # put raw driver exceptions there too).
            if result.get("error") in (
                "Test is not ready to run",
                "No scenarios found for this test",
                "Run test not found",
                SAVED_ROWS_NONE_LEFT,
            ):
                return self.gm.bad_request(result["error"])
            if result.get("status_code") == status.HTTP_503_SERVICE_UNAVAILABLE:
                return Response(
                    self.gm._error_response_body(
                        "Test execution service is unavailable. Please try again later.",
                        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                        code="service_unavailable",
                    ),
                    status=status.HTTP_503_SERVICE_UNAVAILABLE,
                )
            return self.gm.internal_server_error_response(
                "Failed to start test execution. Check the test runs before trying again."
            )

        except Http404:
            return self.gm.not_found("Run test not found")
        except Exception:
            logger.exception("Failed to execute test")
            return self.gm.internal_server_error_response(
                "Failed to execute test. Check the test runs before trying again."
            )

    @staticmethod
    def _execution_failure(run_test, error, *, starting_workflow):
        from temporalio.service import RPCError, RPCStatusCode

        # Classify only typed transport failures during workflow dispatch.
        # Do not infer an outage from exception text or a database failure.
        unavailable = starting_workflow and (
            isinstance(error, ConnectionError)
            or (
                isinstance(error, RPCError)
                and error.status == RPCStatusCode.UNAVAILABLE
            )
        )
        return {
            "success": False,
            "error": (
                "Test execution service is unavailable. Please try again later."
                if unavailable
                else "Failed to start test execution. Check the test runs before trying again."
            ),
            "status_code": (
                status.HTTP_503_SERVICE_UNAVAILABLE
                if unavailable
                else status.HTTP_500_INTERNAL_SERVER_ERROR
            ),
            "run_test_id": str(run_test.id),
        }

    def _execute_with_temporal(
        self,
        run_test: RunTest,
        scenario_ids: list[str],
        simulator_id: str | None,
        max_credits: int | None = None,
        track_run_budget: bool = False,
    ) -> dict:
        """
        Execute test using Temporal workflow.

        Creates TestExecution record and starts TestExecutionWorkflow.
        The workflow handles all orchestration (setup, call creation, execution).
        """
        from simulate.services.harness_usage import (
            NATIVE_RUN_BUDGET_KEY,
            is_cloud_billing_active,
        )
        from simulate.temporal.client import start_test_execution_workflow

        starting_workflow = False
        try:
            # The saved dataset rows that still exist run, by the legacy
            # executor's rule; the workflow's setup applies the same rule. The
            # run is refused before anything starts when none of them is left.
            selected_row_ids, skipped_row_count = TestExecutor(
                initialize_voice_service=False
            )._saved_row_selection(run_test)
            if skipped_row_count:
                logger.warning(
                    "saved_dataset_rows_skipped",
                    run_test_id=str(run_test.id),
                    skipped_row_count=skipped_row_count,
                    remaining_row_count=len(selected_row_ids),
                )
                if not selected_row_ids:
                    return {
                        "success": False,
                        "error": SAVED_ROWS_NONE_LEFT,
                        "run_test_id": str(run_test.id),
                    }
            execution_metadata = {}
            if selected_row_ids:
                execution_metadata["skipped_dataset_row_count"] = skipped_row_count

            # Get simulator agent if provided
            simulator_agent = None
            if simulator_id:
                try:
                    simulator_agent = SimulatorAgent.no_workspace_objects.get(
                        id=simulator_id,
                        organization=run_test.organization,
                        deleted=False,
                    )
                except SimulatorAgent.DoesNotExist:
                    simulator_agent = run_test.simulator_agent
            else:
                simulator_agent = run_test.simulator_agent

            exec_metadata: dict = {
                GRADING_SNAPSHOT_KEY: build_grading_snapshot(run_test),
            }
            if track_run_budget and (
                max_credits is not None or is_cloud_billing_active()
            ):
                exec_metadata[NATIVE_RUN_BUDGET_KEY] = {
                    "max_credits": max_credits,
                    "eval_cost_usd": "0.0000",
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
                execution_metadata=execution_metadata,
            )

            # Start Temporal workflow
            starting_workflow = True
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
                "skipped_dataset_row_count": skipped_row_count,
            }

        except Exception as e:
            logger.exception("Failed to start Temporal workflow")
            return self._execution_failure(
                run_test, e, starting_workflow=starting_workflow
            )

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
        from simulate.temporal.client import start_simulation_runner_workflow

        starting_workflow = False
        try:
            simulator_agent = None
            if simulator_id:
                try:
                    simulator_agent = SimulatorAgent.no_workspace_objects.get(
                        id=simulator_id,
                        organization=run_test.organization,
                        deleted=False,
                    )
                except SimulatorAgent.DoesNotExist:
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
                execution_metadata={"hosted_runner": True},
            )
            call_execution_ids = precreate_alk_sim_call_executions(test_execution)
            mode = self._hosted_runner_mode(run_test, test_execution)

            starting_workflow = True
            workflow_id = start_simulation_runner_workflow(
                test_execution_id=str(test_execution.id),
                run_test_id=str(run_test.id),
                org_id=str(run_test.organization_id),
                scenario_ids=[str(sid) for sid in scenario_ids],
                mode=mode,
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
            logger.exception("Failed to start hosted runner workflow")
            return self._execution_failure(
                run_test, e, starting_workflow=starting_workflow
            )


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
            user_organization = (
                getattr(request, "organization", None) or request.user.organization
            )

            if not user_organization:
                return _gm.not_found("Organization not found for the user.")

            # Get the run test
            get_object_or_404(
                RunTest, id=run_test_id, organization=user_organization, deleted=False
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
            user_organization = (
                getattr(request, "organization", None) or request.user.organization
            )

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
                run_test_id = str(test_execution.run_test_id)
            elif run_test_id:
                # Verify user has access to this run test
                get_object_or_404(
                    RunTest,
                    run_test_workspace_filter(request),
                    id=run_test_id,
                    organization=user_organization,
                    deleted=False,
                )
                test_execution_id = None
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

            # Check if Temporal test execution is enabled
            if getattr(app_settings, "TEMPORAL_TEST_EXECUTION_ENABLED", False):
                result = self._cancel_with_temporal(test_execution)
            else:
                # Cancel using legacy test executor (Celery)
                test_executor = TestExecutor(
                    initialize_voice_service=self._needs_voice_service_for_cancel(
                        test_execution
                    )
                )
                result = test_executor.cancel_test(
                    run_test_id=run_test_id, test_execution_id=test_execution_id
                )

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

    def _cancel_with_temporal(self, test_execution) -> dict:
        """Cancel test execution via Temporal workflow, with DB fallback.

        Tries the native TestExecutionWorkflow, hosted
        SimulationRunnerWorkflow, and any active RerunCoordinatorWorkflow.
        """
        from simulate.models import HostedHarnessJob
        from simulate.services.hosted_harness import request_cancellation
        from simulate.temporal.client import (
            cancel_hosted_harness_gateway_workflow,
            cancel_simulation_runner_workflow,
            cancel_test_execution,
            cancel_workflow,
        )

        test_execution_id = str(test_execution.id)

        hosted_job = HostedHarnessJob.no_workspace_objects.filter(
            test_execution_id=test_execution.id
        ).first()
        if hosted_job is not None:
            reason = "user_canceled"
            request_cancellation(hosted_job, reason)
            try:
                cancel_hosted_harness_gateway_workflow(str(hosted_job.id))
            except Exception:
                logger.exception(
                    "hosted simulation workflow cancellation signal failed job=%s",
                    hosted_job.id,
                )
                from simulate.services.hosted_harness_gateway import (
                    HostedHarnessGateway,
                )

                HostedHarnessGateway(require_provider=False).cancel(
                    hosted_job, reason=reason
                )
            return {
                "success": True,
                "message": "Cancellation signal sent to hosted simulation",
                "test_execution_id": test_execution_id,
            }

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

    def _needs_voice_service_for_cancel(self, test_execution) -> bool:
        return (
            CallExecution.objects.filter(test_execution=test_execution)
            .exclude(service_provider_call_id__isnull=True)
            .exclude(service_provider_call_id="")
            .exists()
        )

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
            user_organization = (
                getattr(request, "organization", None) or request.user.organization
            )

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


class RunTestAPIView(APIView):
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
        - summary: return the bounded list-card representation
        """
        try:
            # Get the organization of the logged-in user
            user_organization = (
                getattr(request, "organization", None) or request.user.organization
            )

            if not user_organization:
                return _gm.not_found("Organization not found for the user.")

            query_data = request.validated_query_data
            search_query = query_data.get("search", "").strip()
            summary = query_data.get("summary", False)

            # Filter run tests by organization (only non-deleted)
            run_tests = RunTest.objects.filter(
                organization=user_organization,
                deleted=False,
            )
            run_tests = (
                _request_run_test_summary_queryset(request)
                if summary
                else _request_run_test_queryset(run_tests, request)
            )

            # Apply search filter if search query is provided
            if search_query:
                # Create case-insensitive regex pattern for search
                pattern = rf"(?i){re.escape(search_query)}"
                run_tests = run_tests.filter(
                    models.Q(name__regex=pattern)
                    | models.Q(
                        **{
                            (
                                "_owned_agent_definition__agent_name__regex"
                                if summary
                                else "agent_definition__agent_name__regex"
                            ): pattern
                        }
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
        except APIException:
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
            200: TestExecutionListPageSerializer,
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
            user_organization = (
                getattr(request, "organization", None) or request.user.organization
            )

            if not user_organization:
                return _gm.not_found("Organization not found for the user.")

            # Get query parameters
            search_query = request.validated_query_data["search"]
            status_filter = request.validated_query_data["status"]

            # Filter test executions by organization and workspace
            test_executions = (
                user_executions()
                .filter(
                    run_test_workspace_filter(request, "run_test"),
                    run_test__organization=user_organization,
                    run_test__deleted=False,
                )
                .select_related("run_test", "run_test__agent_definition")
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

            # Serialize the data. Whether each run keeps recordings is asked
            # for the page at once; the nested calls read the shared answer.
            # Where that cannot be answered, the page is not served.
            serializer = TestExecutionSerializer(
                result_page,
                many=True,
                context=_recording_verdict(
                    recordings_kept_context_for_test_executions, result_page
                ),
            )

            # Return paginated response
            return paginator.get_paginated_response(serializer.data)

        except NotFound:
            raise
        except APIException:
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
            user_organization = (
                getattr(request, "organization", None) or request.user.organization
            )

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
            call_executions = CallExecution.objects.filter(
                run_test_workspace_filter(request, "test_execution__run_test"),
                test_execution__run_test__organization=user_organization,
                test_execution__run_test__deleted=False,
                simulation_call_type=CallExecution.SimulationCallType.VOICE,
            ).select_related("test_execution", "test_execution__run_test", "scenario")

            # Apply search filter if search query is provided
            if search_query:
                pattern = rf"(?i){re.escape(search_query)}"
                call_executions = call_executions.filter(
                    models.Q(phone_number__regex=pattern)
                    | models.Q(scenario__name__regex=pattern)
                )

            # Apply status filter if provided
            if status_filter:
                call_executions = call_executions.filter(status=status_filter)

            # Apply test execution filter if provided
            if test_execution_id:
                call_executions = call_executions.filter(
                    test_execution_id=test_execution_id
                )

            # Order by updated date (newest/most recently rerun first)
            call_executions = call_executions.order_by("-updated_at")

            # Apply pagination
            paginator = ExtendedPageNumberPagination()
            result_page = paginator.paginate_queryset(call_executions, request)

            # Serialize the data. The page's rows can belong to several run
            # tests: whether each keeps recordings is asked for all at once.
            # Where that cannot be answered, the page is not served.
            serializer = CallExecutionSerializer(
                result_page,
                many=True,
                context=_recording_verdict(recordings_kept_context, result_page),
            )

            # Return paginated response
            return paginator.get_paginated_response(serializer.data)

        except NotFound:
            raise
        except APIException:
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
            user_organization = (
                getattr(request, "organization", None) or request.user.organization
            )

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

            # --- Eval metrics: aggregated in SQL via jsonb_each ---
            eval_query, eval_params = get_kpi_eval_metrics_query(test_execution_id)
            with connection.cursor() as cursor:
                cursor.execute(eval_query, eval_params)
                eval_rows = cursor.fetchall()

            # Assemble eval averages from SQL results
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

            # Fetch choices config for choice-type eval metrics
            if choice_counts:
                simulate_eval_configs = SimulateEvalConfig.objects.filter(
                    id__in={metric_id for metric_id, _ in choice_counts}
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
                    owned_scenario_graphs(
                        organization_id=user_organization.pk,
                        workspace_id=getattr(
                            getattr(request, "workspace", None), "pk", None
                        ),
                    )
                    .filter(scenario_id__in=unique_scenarios, is_active=True)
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
                    if test_executor.status in _FINISHED_EXECUTION_STATUSES
                    else None
                ),
                "failing_calls": (
                    failing_call_count(test_executor)
                    if test_executor.status in _FINISHED_EXECUTION_STATUSES
                    else None
                ),
                # Debug failures opens a run's earlier analysis even when the rule
                # would refuse a new one.
                "has_debug_failures_analysis": (
                    has_debug_failures_analysis(test_executor)
                    if test_executor.status in _FINISHED_EXECUTION_STATUSES
                    else None
                ),
                "total_duration": total_duration,
                # Saved dataset rows that no longer existed when the run
                # started, so it skipped them (0 when none).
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
            traceback.print_exc()
            return _gm.internal_server_error_response(
                f"Failed to retrieve KPI data: {str(e)}"
            )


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
            enforce_page_size(request.query_params.get("limit"))
            # Get the organization of the logged-in user
            user_organization = (
                getattr(request, "organization", None) or request.user.organization
            )

            if not user_organization:
                return _gm.not_found("Organization not found for the user.")

            # Get the run test
            run_test = get_object_or_404(
                RunTest, id=run_test_id, organization=user_organization, deleted=False
            )

            # Get query parameters for call executions
            search_query = request.query_params.get("search", "").strip()
            status_filter = request.query_params.get("status", "").strip()

            # Get call executions for this run test (across all test executions)
            call_executions = (
                CallExecution.objects.filter(
                    test_execution__in=user_executions().filter(run_test=run_test)
                )
                .select_related(
                    "scenario",
                    "test_execution",
                    "test_execution__simulator_agent",
                    "test_execution__agent_definition",
                )
                .prefetch_related("transcripts", "snapshots")
            )

            # Apply search filter if search query is provided
            if search_query:
                pattern = rf"(?i){re.escape(search_query)}"
                call_executions = call_executions.filter(
                    models.Q(phone_number__regex=pattern)
                    | models.Q(scenario__name__regex=pattern)
                )

            # Apply status filter if provided
            if status_filter:
                call_executions = call_executions.filter(status=status_filter)

            # Get pagination parameters
            page_size = int(request.query_params.get("limit", 10))
            page_number = int(request.query_params.get("page", 1))

            # Get total count for pagination metadata
            count_query, count_params = (
                get_combined_call_executions_and_snapshots_count_query(
                    run_test_id=run_test.id,
                    search_pattern=search_query,
                    status_filter=status_filter,
                )
            )

            with connection.cursor() as cursor:
                cursor.execute(count_query, count_params)
                total_items = cursor.fetchone()[0]

            offset, _ = page_bounds(page_number, page_size, total_items, first_page=1)
            union_query, union_params = (
                get_combined_call_executions_and_snapshots_query(
                    run_test_id=run_test.id,
                    search_pattern=search_query,
                    status_filter=status_filter,
                    page_size=page_size,
                    offset=offset,
                )
            )
            with connection.cursor() as cursor:
                cursor.execute(union_query, union_params)
                paginated_items = cursor.fetchall()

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
                    )
                    .prefetch_related("transcripts")
                )

                for call_exec in call_execs:
                    call_executions_dict[str(call_exec.id)] = call_exec

            # Batch load snapshots
            snapshots_dict = {}
            if snapshot_ids:
                snapshots = CallExecutionSnapshot.objects.filter(
                    id__in=snapshot_ids
                ).select_related(
                    "call_execution",
                    "call_execution__scenario",
                    "call_execution__test_execution",
                    "call_execution__test_execution__simulator_agent",
                    "call_execution__test_execution__agent_definition",
                    "call_execution__test_execution__agent_version",
                    "call_execution__agent_version",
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
            # Whether each row's run keeps recordings, asked for the whole
            # page at once and shared by every serializer below. Where that
            # cannot be answered, the page is not served.
            recordings_memo = _recording_verdict(
                prime_recordings_kept,
                [
                    *call_executions_dict.values(),
                    *(snapshot.call_execution for snapshot in snapshots_dict.values()),
                ],
            )

            page_scenario_ids = {
                call.scenario_id for call in call_executions_dict.values()
            } | {
                snapshot.call_execution.scenario_id
                for snapshot in snapshots_dict.values()
            }
            page_scenarios = owned_call_scenario_map(
                {call.pk for call in call_executions_dict.values()}
                | {snapshot.call_execution_id for snapshot in snapshots_dict.values()},
                caller_tenant=(
                    user_organization.pk,
                    getattr(getattr(request, "workspace", None), "pk", None),
                ),
            )
            page_graphs = owned_active_graph_map(
                page_scenario_ids,
                organization_id=user_organization.pk,
                workspace_id=getattr(getattr(request, "workspace", None), "pk", None),
            )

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
                            context={
                                "request": request,
                                "owned_call_scenarios": page_scenarios,
                                "owned_scenario_graphs": page_graphs,
                                "eval_configs": page_eval_configs_map,
                                "mark_removed_only": True,
                                RECORDINGS_KEPT_CONTEXT_KEY: recordings_memo,
                            },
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
                            context={
                                "request": request,
                                "owned_call_scenarios": page_scenarios,
                                "owned_scenario_graphs": page_graphs,
                                RECORDINGS_KEPT_CONTEXT_KEY: recordings_memo,
                            },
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
        except APIException:
            raise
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
        organization = (
            getattr(request, "organization", None) or request.user.organization
        )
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
            enforce_page_size(request.query_params.get("limit"))
            # Get the organization of the logged-in user
            user_organization = (
                getattr(request, "organization", None) or request.user.organization
            )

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
                TestExecution.objects.select_related("run_test"),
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
                    "test_execution",
                    "test_execution__simulator_agent",
                    "test_execution__agent_definition",
                    "test_execution__run_test",
                    "test_execution__run_test__agent_definition",
                )
                .prefetch_related("transcripts", "snapshots", "chat_messages")
            ).order_by("created_at")

            # ``all_objects``: an eval removed from the environment keeps its
            # stored verdicts and its column on this surface, marked rather
            # than hidden. ``select_related`` covers the template reads in
            # ``build_eval_column`` and in the row serializer's
            # ``template_type`` lookup.
            all_eval_configs = list(
                SimulateEvalConfig.all_objects.filter(
                    run_test=test_execution.run_test
                ).select_related("eval_template")
            )
            all_eval_configs_map = {
                str(config.id): config for config in all_eval_configs
            }
            # The live-only view. The list builds a fresh column order; the map
            # is only what grouping is handed, an argument it accepts and never
            # reads. Filters deliberately resolve against every config instead.
            eval_configs = [config for config in all_eval_configs if not config.deleted]
            eval_configs_map = {str(config.id): config for config in eval_configs}

            # Reuse the scoped scenario read for call names/ids and graph
            # scalars. No separate ScenarioGraph query or raw scenario FK
            # hydration is needed. Calls can reference historical scenarios
            # absent from scenario_ids; only live snapshot scenarios contribute
            # dynamic columns, as before.
            organization_id = test_execution.run_test.organization_id
            workspace_id = getattr(getattr(request, "workspace", None), "pk", None)
            scenario_ids = {str(pk) for pk in test_execution.scenario_ids}
            scenario_details = list(
                owned_scenarios_with_active_graph(
                    organization_id=organization_id, workspace_id=workspace_id
                )
                .filter(
                    Q(id__in=test_execution.scenario_ids)
                    | Q(id__in=call_executions.order_by().values("scenario_id"))
                )
                .select_related("dataset")
                .order_by("name")
            )
            scenario_details_map = {
                str(scenario.id): scenario for scenario in scenario_details
            }
            scenarios = [
                scenario
                for scenario in scenario_details
                if not scenario.deleted and str(scenario.id) in scenario_ids
            ]
            scenarios_map = {str(scenario.id): scenario for scenario in scenarios}

            error_messages = []

            # Get agent_type from the test execution's historical data
            run_test = test_execution.run_test
            agent_version = test_execution.agent_version
            agent_definition = test_execution.agent_definition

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
            elif agent_definition:
                agent_type = agent_definition.agent_type
            elif run_test.agent_definition:
                # Fallback to run_test's agent_definition for legacy executions
                agent_type = run_test.agent_definition.agent_type
            else:
                # Prompt-based simulations are always TEXT/chat type
                agent_type = AgentDefinition.AgentTypeChoices.TEXT

            # Get or create default column order (needed for both grouped and non-grouped responses)
            column_order = test_execution.execution_metadata.get("column_order", [])

            # Normalize legacy camelCase keys and id values in stored column_order
            # entries so the response is always snake_case for the frontend. Old
            # records (and DEFAULT_*_SIM_COL constants) were written with
            # "columnName" keys and camelCase id values like "callDetails";
            # the frontend grid matches cell renderers by snake_case ids, so
            # legacy rows render empty cells until normalized here.
            column_order_mutated = False
            for _col in column_order:
                if not isinstance(_col, dict):
                    continue
                if "columnName" in _col and "column_name" not in _col:
                    _col["column_name"] = _col.pop("columnName")
                    column_order_mutated = True
                legacy_id = _col.get("id")
                if legacy_id in LEGACY_SIM_COLUMN_ID_MAP:
                    _col["id"] = LEGACY_SIM_COLUMN_ID_MAP[legacy_id]
                    column_order_mutated = True
            if column_order_mutated:
                test_execution.execution_metadata["column_order"] = column_order
                test_execution.save(update_fields=["execution_metadata"])

            if not column_order or not test_execution.execution_metadata.get(
                "Provider", False
            ):
                # Create default column order based on agent type
                if agent_type == AgentDefinition.AgentTypeChoices.VOICE:
                    default_columns = copy.deepcopy(DEFAULT_VOICE_SIM_COL)
                else:
                    # Chat (text) agent type columns with chat metrics from conversation_metrics_data
                    logger.info("Creating default column order for chat agent")
                    default_columns = copy.deepcopy(DEFAULT_CHAT_SIM_COL)

                for eval_config in eval_configs:
                    default_columns.append(build_eval_column(eval_config))

                # Save the default column order
                test_execution.execution_metadata["column_order"] = default_columns
                test_execution.execution_metadata["Provider"] = True
                test_execution.save(update_fields=["execution_metadata"])
                column_order = default_columns

            # The fallback reads a row id from caller-written call_metadata,
            # so only this execution's own organization is read (T6 #7d).
            column_order, scenario_columns_changed = reconcile_scenario_column_order(
                scenarios=scenarios,
                call_executions=call_executions,
                column_order=column_order,
                organization_id=test_execution.run_test.organization_id,
            )
            if scenario_columns_changed:
                test_execution.execution_metadata["column_order"] = column_order
                test_execution.save(update_fields=["execution_metadata"])

            evaluated_eval_ids = set()
            harness_eval_outputs = {}
            for eo in CallExecution.objects.filter(
                test_execution=test_execution
            ).values_list("eval_outputs", flat=True):
                if isinstance(eo, dict):
                    evaluated_eval_ids.update(eo.keys())
                    for eval_id, eval_output in eo.items():
                        if (
                            isinstance(eval_output, dict)
                            and eval_output.get("source") == "harness"
                        ):
                            harness_eval_outputs.setdefault(str(eval_id), eval_output)
            # Reconciled against every config the run test has ever had, so a
            # removed eval keeps its column and the table can draw it marked.
            column_order, eval_columns_changed = reconcile_eval_column_order(
                column_order=column_order,
                eval_configs=all_eval_configs,
                evaluated_eval_ids=evaluated_eval_ids,
                harness_eval_outputs=harness_eval_outputs,
            )
            if eval_columns_changed:
                test_execution.execution_metadata["column_order"] = column_order
                test_execution.save(update_fields=["execution_metadata"])

            # Collect any missing tool evaluation columns from call executions' evaluation_data
            # This ensures that tool columns that were added during execution are included

            if (
                test_execution.status == TestExecution.ExecutionStatus.COMPLETED
                and test_execution.run_test.enable_tool_evaluation
            ):
                existing_column_ids = {col.get("id") for col in column_order}
                existing_tool_column_names = {
                    col.get("column_name") or col.get("columnName")
                    for col in column_order
                    if col.get("type") == "tool_evaluation"
                }

                missing_tool_columns = []
                for call_execution in call_executions:
                    if (
                        call_execution.evaluation_data
                        and "tool_column_order" in call_execution.evaluation_data
                    ):
                        tool_columns = call_execution.evaluation_data.get(
                            "tool_column_order", []
                        )
                        for col in tool_columns:
                            col_id = col.get("id")
                            col_name = col.get("column_name") or col.get("columnName")
                            # Only add if this column ID doesn't exist and name doesn't exist
                            if (
                                col_id
                                and col_id not in existing_column_ids
                                and col_name not in existing_tool_column_names
                            ):
                                missing_tool_columns.append(col)
                                existing_column_ids.add(col_id)
                                existing_tool_column_names.add(col_name)

                # Append missing tool columns to column_order
                if missing_tool_columns:
                    column_order.extend(missing_tool_columns)
                    # Update test_execution's column_order with the missing columns
                    test_execution.execution_metadata["column_order"] = column_order
                    test_execution.save(update_fields=["execution_metadata"])

            # CSAT is the user-facing meaning of overall_score for simulation
            # calls.  Older executions persisted this column as hidden and
            # labelled "Overall Score", which made completed hosted CSAT look
            # absent even though the value was present on every call.
            csat_column_changed = False
            for col in column_order:
                if not isinstance(col, dict) or col.get("id") != "overall_score":
                    continue
                if col.get("column_name") != "CSAT":
                    col["column_name"] = "CSAT"
                    csat_column_changed = True
                if col.get("visible") is not True:
                    col["visible"] = True
                    csat_column_changed = True
            if csat_column_changed:
                test_execution.execution_metadata["column_order"] = column_order
                test_execution.save(update_fields=["execution_metadata"])

            # Ensure voice executions always expose per-call system metric columns.
            if agent_type == AgentDefinition.AgentTypeChoices.VOICE:
                required_voice_columns = {
                    "turn_count": {
                        "column_name": "Turn Count",
                        "id": "turn_count",
                        "visible": True,
                    },
                    "agent_talk_percentage": {
                        "column_name": "Agent Talk (%)",
                        "id": "agent_talk_percentage",
                        "visible": True,
                    },
                }

                existing_by_id = {
                    col.get("id"): col
                    for col in column_order
                    if isinstance(col, dict) and col.get("id")
                }

                did_update_columns = False

                # Add missing columns
                for column_id, required_col in required_voice_columns.items():
                    if column_id not in existing_by_id:
                        column_order.append(copy.deepcopy(required_col))
                        did_update_columns = True

                # Normalize existing column metadata (rename old labels, keep visible).
                # Migrate any legacy camelCase "columnName" key to snake_case "column_name".
                for col in column_order:
                    if not isinstance(col, dict):
                        continue
                    column_id = col.get("id")
                    if column_id not in required_voice_columns:
                        continue

                    # Migrate legacy camelCase key if present
                    if "columnName" in col and "column_name" not in col:
                        col["column_name"] = col.pop("columnName")
                        did_update_columns = True

                    required_col = required_voice_columns[column_id]
                    required_name = required_col["column_name"]
                    if col.get("column_name") != required_name:
                        col["column_name"] = required_name
                        did_update_columns = True

                    if col.get("visible") is False:
                        col["visible"] = True
                        did_update_columns = True

                if did_update_columns:
                    test_execution.execution_metadata["column_order"] = column_order
                    test_execution.save(update_fields=["execution_metadata"])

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
                start, end = page_bounds(
                    page, page_size, len(call_executions), first_page=1
                )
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

            # While the run is pending, running or evaluating, an active call's
            # status replaces the stored status; otherwise the stored status is
            # shown. Every call of the run counts, whatever the page, search or
            # filters.
            execution_status = test_execution.status
            if execution_status in (
                TestExecution.ExecutionStatus.PENDING,
                TestExecution.ExecutionStatus.RUNNING,
                TestExecution.ExecutionStatus.EVALUATING,
            ):
                call_statuses = set(
                    test_execution.calls.order_by()
                    .values_list("status", flat=True)
                    .distinct()
                )
                execution_status = next(
                    (
                        call_status
                        for call_status in (
                            CallExecution.CallStatus.PENDING,
                            CallExecution.CallStatus.REGISTERED,
                            CallExecution.CallStatus.ONGOING,
                            CallExecution.CallStatus.ANALYZING,
                        )
                        if call_status in call_statuses
                    ),
                    execution_status,
                )

            # Order by updated date (newest/most recently rerun first) - only for non-grouped results
            call_executions = call_executions.order_by("-updated_at")

            # Apply pagination to call executions
            paginator = ExtendedPageNumberPagination()
            try:
                paginated_calls = paginator.paginate_queryset(call_executions, request)
            except NotFound:
                # Invalid page (e.g. page 2 when only 1 page exists) — return early
                total_count = call_executions.count()
                try:
                    page_size = int(request.query_params.get("limit", 30))
                except (ValueError, TypeError):
                    page_size = 30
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
                        "status": execution_status,
                    },
                    status=status.HTTP_200_OK,
                )

            # Bulk fetch dataset session_ids (Row.metadata["session_id"]) for this page to avoid N+1.
            row_ids = set()
            for call_execution in paginated_calls:
                row_id = getattr(call_execution, "row_id", None)
                if (
                    not row_id
                    and hasattr(call_execution, "call_metadata")
                    and isinstance(call_execution.call_metadata, dict)
                ):
                    row_id = call_execution.call_metadata.get("row_id")
                if row_id:
                    row_ids.add(str(row_id))

            # The live snapshot scenarios are already loaded and caller-scoped.
            is_replay = any(
                isinstance(scenario.metadata, dict)
                and scenario.metadata.get("created_from") == "replay_session"
                for scenario in scenarios
            )

            # A row id can come from caller-written call_metadata, so the
            # rows, columns and cells are read only from live data of this
            # execution's own organization (T6 #7d).
            organization_id = test_execution.run_test.organization_id
            row_session_id_map = {}
            if row_ids:
                for row_id, metadata in (
                    org_rows(organization_id)
                    .filter(id__in=row_ids)
                    .values_list("id", "metadata")
                ):
                    baseline_id = resolve_baseline_id(metadata, is_replay=is_replay)
                    if baseline_id:
                        row_session_id_map[str(row_id)] = baseline_id

            # Batch-prefetch scenario column data (Row, Column, Cell) to avoid N+1 in serializer
            rows_map = {}  # row_id -> Row instance
            columns_by_dataset = {}  # dataset_id -> [Column, ...]
            cells_by_row = {}  # row_id -> {column_id -> Cell}
            if row_ids:
                rows_qs = (
                    org_rows(organization_id)
                    .filter(id__in=row_ids)
                    .select_related("dataset")
                )
                for row in rows_qs:
                    rows_map[str(row.id)] = row

                # Collect all dataset column_order IDs across all rows
                all_column_ids = set()
                dataset_ids_seen = set()
                for row in rows_map.values():
                    if row.dataset and row.dataset.id not in dataset_ids_seen:
                        dataset_ids_seen.add(row.dataset.id)
                        all_column_ids.update(row.dataset.column_order or [])

                # Batch-fetch all columns
                columns_qs = org_columns(organization_id).filter(
                    id__in=list(all_column_ids)
                )
                columns_map = {str(col.id): col for col in columns_qs}
                for row in rows_map.values():
                    if row.dataset:
                        ds_id = str(row.dataset.id)
                        if ds_id not in columns_by_dataset:
                            columns_by_dataset[ds_id] = [
                                columns_map[str(cid)]
                                for cid in (row.dataset.column_order or [])
                                if str(cid) in columns_map
                            ]

                # Batch-fetch all cells for these rows
                cells_qs = org_cells(organization_id).filter(row_id__in=list(rows_map))
                for cell in cells_qs:
                    r_id = str(cell.row_id)
                    c_id = str(cell.column_id)
                    if r_id not in cells_by_row:
                        cells_by_row[r_id] = {}
                    cells_by_row[r_id][c_id] = cell

            # Batch-prefetch rerun snapshots for paginated calls
            call_ids = [str(ce.id) for ce in paginated_calls]
            snapshots_by_call = {}
            if call_ids:
                snapshots_qs = CallExecutionSnapshot.objects.filter(
                    call_execution_id__in=call_ids,
                    rerun_type=CallExecutionSnapshot.RerunType.CALL_AND_EVAL,
                ).order_by("-snapshot_timestamp")
                for snapshot in snapshots_qs:
                    ce_id = str(snapshot.call_execution_id)
                    if ce_id not in snapshots_by_call:
                        snapshots_by_call[ce_id] = []
                    snapshots_by_call[ce_id].append(snapshot)

            # Root authorization above establishes the run-organization floor.
            # Keep exact workspace equality for non-legacy runs; only the root
            # guard can admit a NULL-workspace run into a default-workspace read.
            page_scenarios = {}
            page_graphs = {}
            if test_execution.run_test.workspace_id in (None, workspace_id):
                for call in paginated_calls:
                    scenario = scenario_details_map.get(str(call.scenario_id))
                    if scenario is None:
                        continue
                    page_scenarios[str(call.pk)] = {
                        "id": str(scenario.pk),
                        "name": scenario.name,
                    }
                    if scenario._owned_graph_id is not None:
                        page_graphs[str(scenario.pk)] = SimpleNamespace(
                            id=scenario._owned_graph_id,
                            graph_config=scenario._owned_graph_config,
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
                    "request": request,
                    "owned_call_scenarios": page_scenarios,
                    "owned_scenario_graphs": page_graphs,
                    # Includes removed configs, so the serializer's own marker
                    # stamps their verdicts instead of dropping the rows.
                    # Deliberately no ``mark_removed_only``: this surface
                    # already resolves ``template_type``, the config-name
                    # fallback and the error-localizer flag for live evals.
                    "eval_configs": all_eval_configs_map,
                    "scenarios": scenarios_map,
                    "row_session_id_map": row_session_id_map,
                    "rows_map": rows_map,
                    "columns_by_dataset": columns_by_dataset,
                    "cells_by_row": cells_by_row,
                    "snapshots_by_call": snapshots_by_call,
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
            response_data["status"] = execution_status
            response_data["provider"] = (
                execution_agent_provider(test_execution)
                if test_execution.agent_definition_id or test_execution.agent_version_id
                else "prompt"
            )
            response_data["agent_type"] = agent_type

            return Response(response_data, status=status.HTTP_200_OK)

        except Http404:
            # The scoped lookup above: an id that names nothing and one the
            # caller cannot see get the same documented 404, never a 500.
            return _gm.not_found("Test execution not found.")
        except APIException:
            raise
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
            user_organization = (
                getattr(request, "organization", None) or request.user.organization
            )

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
                completed=Count("id", filter=Q(status="completed")),
                failed=Count("id", filter=Q(status="failed")),
            )
            total_test_runs = stats["total"]
            completed_calls = stats["completed"]
            failed_calls = stats["failed"]

            # Calculate pass rate (completed calls / total calls)
            pass_rate = (
                round((completed_calls / total_test_runs * 100), 1)
                if total_test_runs > 0
                else 0
            )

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
            user_organization = (
                getattr(request, "organization", None) or request.user.organization
            )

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
            user_organization = (
                getattr(request, "organization", None) or request.user.organization
            )

            if not user_organization:
                return _gm.not_found("Organization not found for the user.")

            # Get the run test
            run_test = get_object_or_404(
                RunTest, id=run_test_id, organization=user_organization, deleted=False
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
            user_organization = (
                getattr(request, "organization", None) or request.user.organization
            )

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
                # Live rows of this execution's own organization only: the
                # row id can come from caller-written call_metadata (T6 #7d).
                metadata = (
                    org_rows(call_execution.test_execution.run_test.organization_id)
                    .filter(id=row_id)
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
            pcd = call_execution.provider_call_data or {}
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

    # used only for marking call failed.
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
            # Get the organization of the logged-in user
            user_organization = (
                getattr(request, "organization", None) or request.user.organization
            )

            if not user_organization:
                return self.gm.bad_request("Organization not found for the user")

            # Get the call execution
            get_object_or_404(
                CallExecution,
                run_test_workspace_filter(request, "test_execution__run_test"),
                id=call_execution_id,
                test_execution__run_test__organization=user_organization,
                test_execution__run_test__deleted=False,
            )

            new_status = request.validated_data["status"]
            # Do NOT persist raw error details from the client into DB.
            # Use a safe generic reason instead (prevents leaking internal errors/stacktraces).
            generic_failure_reason = "Error processing simulation"
            ended_reason = request.validated_data.get("ended_reason")

            # Update status atomically
            with transaction.atomic():
                # Lock the call execution to prevent race conditions
                call_execution_locked = CallExecution.objects.select_for_update().get(
                    id=call_execution_id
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
                keeps_reason = False
                if new_status == CallExecution.CallStatus.FAILED:
                    # A call that already shows why it failed keeps that reason
                    # and its record: one of our failure sentences, or the usage
                    # check's own reason, recorded for that text. The client's
                    # report of the same failure does not replace it.
                    source = recorded_ended_reason_source(call_execution_locked)
                    keeps_reason = source is not None and (
                        call_execution_locked.ended_reason in FAILURE_REASONS_KEPT
                        or source == EndedReasonSource.USAGE
                    )
                    if keeps_reason:
                        ended_reason = call_execution_locked.ended_reason
                    else:
                        set_ended_reason(
                            call_execution_locked,
                            generic_failure_reason,
                            EndedReasonSource.FIXED,
                        )
                        ended_reason = generic_failure_reason
                elif (
                    new_status == CallExecution.CallStatus.CANCELLED
                    and ended_reason is not None
                ):
                    # For cancellations, keep existing behavior (optional reason), but avoid accidental leakage.
                    # The reason is the organization's own client's text.
                    set_ended_reason(
                        call_execution_locked,
                        str(ended_reason)[:200],
                        EndedReasonSource.ORGANIZATION,
                    )
                    ended_reason = call_execution_locked.ended_reason
                elif (
                    new_status == CallExecution.CallStatus.COMPLETED
                    and ended_reason is not None
                ):
                    # For completed with error (partial completion), store the error reason
                    # This happens when a chat had some successful turns before failing
                    # The client's error text can carry a provider's error, so a
                    # shared link shows "The call ended." for it.
                    set_ended_reason(
                        call_execution_locked,
                        str(ended_reason)[:200],
                        EndedReasonSource.PROVIDER_ERROR,
                    )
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
                if ended_reason is not None and not keeps_reason:
                    update_fields += ["ended_reason", "call_metadata"]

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
            user_organization = (
                getattr(request, "organization", None) or request.user.organization
            )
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
            vapi = pcd.get("vapi") or {}
            provider_log_url = (vapi.get("artifact") or {}).get("logUrl")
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
                            vapi.get("id") if isinstance(vapi, dict) else None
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

            logs_serializer = CallExecutionLogsResponseSerializer(
                {
                    "results": results,
                    "source": source,
                    "ingestion_pending": ingestion_pending,
                }
            )
            return paginator.get_paginated_response(logs_serializer.data)

        except Http404:
            return self.gm.not_found("Call execution not found.")
        except APIException:
            raise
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
            user_organization = (
                getattr(request, "organization", None) or request.user.organization
            )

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
            column_order = request.validated_data["column_order"]
            test_execution.execution_metadata["column_order"] = column_order
            test_execution.save()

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
            user_organization = (
                getattr(request, "organization", None) or request.user.organization
            )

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
            user_organization = (
                getattr(request, "organization", None) or request.user.organization
            )

            if not user_organization:
                return self._gm.not_found("Organization not found for the user.")

            run_test = get_object_or_404(
                RunTest,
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
                # The delete leaves an environment's run without its execution, like
                # a run not begun yet; hide each finished one with it.
                HostedHarnessJob.no_workspace_objects.filter(
                    test_execution_id__in=deleted_ids,
                    environment__isnull=False,
                    state__in=finished,
                ).update(deleted=True, deleted_at=timezone.now())
                # Hard delete (cascades to call executions)
                test_executions.delete()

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
            user_organization = (
                getattr(request, "organization", None) or request.user.organization
            )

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

            # Do not replace metadata that a worker may have updated after
            # this view loaded the call (including its provider usage journal).
            call_execution.deleted = True
            call_execution.deleted_at = timezone.now()
            call_execution.save(update_fields=["deleted", "deleted_at", "updated_at"])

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
            user_organization = (
                getattr(request, "organization", None) or request.user.organization
            )

            if not user_organization:
                return self.gm.not_found("Organization not found for the user.")

            # Get the run test
            run_test = get_object_or_404(
                RunTest, id=run_test_id, organization=user_organization, deleted=False
            )

            # Check if run test has any running test executions
            running_executions = TestExecution.objects.filter(
                run_test=run_test, status=TestExecution.ExecutionStatus.RUNNING
            ).exists()

            if running_executions:
                return self.gm.bad_request(
                    "Cannot delete a run test that has test executions currently running."
                )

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


class RunTestComponentsUpdateView(APIView):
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
            user_organization = (
                getattr(request, "organization", None) or request.user.organization
            )

            if not user_organization:
                return self.gm.not_found("Organization not found for the user.")

            # Scope the root before any mutation; hydrate relations only on reload.
            run_test = get_object_or_404(
                _request_run_test_queryset(
                    RunTest.no_workspace_objects,
                    request,
                    related=False,
                ),
                id=run_test_id,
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
                        agent_definition = AgentDefinition.no_workspace_objects.get(
                            id=agent_definition_id,
                            organization=user_organization,
                            workspace=request.workspace,
                            deleted=False,
                        )
                        run_test.agent_definition = agent_definition
                        # Not agent_definition.latest_version: that follows the
                        # FK alone and could pin another tenant's mixed child.
                        latest_version = (
                            _scoped_agent_versions(user_organization, request.workspace)
                            .filter(agent_definition=agent_definition)
                            .first()
                        )
                        run_test.agent_version = latest_version
                        new_agent_version = latest_version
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
                        "workspace": request.workspace,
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
                        simulator_agent = SimulatorAgent.no_workspace_objects.get(
                            id=simulator_agent_id,
                            organization=user_organization,
                            workspace=request.workspace,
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

                    scenarios_to_set = _visible_run_test_scenarios(
                        scenario_ids,
                        user_organization,
                        request.workspace,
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
                    _run_test_response_data(run_test, request=request),
                    status=status.HTTP_200_OK,
                )

        except (Http404, RunTest.DoesNotExist):
            return self.gm.not_found("Run test not found")
        except APIException:
            raise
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
            user_organization = (
                getattr(request, "organization", None) or request.user.organization
            )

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
            user_organization = (
                getattr(request, "organization", None) or request.user.organization
            )

            if not user_organization:
                return _gm.not_found("Organization not found for the user.")

            # Get the run test and verify it belongs to the user's organization
            run_test = get_object_or_404(
                RunTest, id=run_test_id, organization=user_organization, deleted=False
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
        except APIException:
            raise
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
            user_organization = (
                getattr(request, "organization", None) or request.user.organization
            )

            if not user_organization:
                return self.gm.not_found("Organization not found for the user.")

            # Get the run test and verify it belongs to the user's organization
            run_test = get_object_or_404(
                RunTest, id=run_test_id, organization=user_organization, deleted=False
            )

            evaluations_config = request.validated_data["evaluations_config"]

            # Get existing eval config names for this run test
            existing_eval_configs = SimulateEvalConfig.objects.filter(
                run_test=run_test, deleted=False
            )
            existing_names = {
                config.name for config in existing_eval_configs if config.name
            }

            # An invalid Choices score override refuses the whole batch with a
            # 400 before any config is saved.
            for eval_config_data in evaluations_config:
                eval_template = EvalTemplate.no_workspace_objects.filter(
                    visible_eval_template_query(
                        user_organization,
                        getattr(request, "workspace", None),
                    ),
                    id=eval_config_data.get("template_id"),
                ).first()
                if eval_template is not None:
                    validate_choice_score_override(
                        eval_template, eval_config_data.get("config", {})
                    )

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

                    runtime_config = normalize_eval_runtime_config(
                        eval_template.config,
                        eval_config_data.get("config", {}),
                    )

                    # Create SimulateEvalConfig
                    simulate_eval = SimulateEvalConfig.objects.create(
                        eval_template=eval_template,
                        name=eval_name,
                        config=runtime_config,
                        mapping=eval_config_data.get("mapping", {}),
                        run_test=run_test,
                        filters=eval_config_data.get("filters", []),
                        error_localizer=eval_config_data.get("error_localizer", False),
                        model=eval_config_data.get("model", None),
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
                return self.gm.bad_request(
                    "Failed to create any evaluation configs"
                    + (f": {'; '.join(errors)}" if errors else "")
                )

        except Http404:
            return self.gm.not_found("Run test not found")
        except ChoiceScoreOverrideError as e:
            return self.gm.bad_request(str(e))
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
            user_organization = (
                getattr(request, "organization", None) or request.user.organization
            )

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
            user_organization = (
                getattr(request, "organization", None) or request.user.organization
            )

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
            ).exists()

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

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self._gm = GeneralMethods()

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
            user_organization = (
                getattr(request, "organization", None) or request.user.organization
            )

            if not user_organization:
                return _gm.not_found("Organization not found for the user.")

            validated = request.validated_data

            # Get the run test and verify it belongs to the user's organization
            run_test = get_object_or_404(
                RunTest, id=run_test_id, organization=user_organization, deleted=False
            )

            # Get the eval config and verify it belongs to the run test
            eval_config = get_object_or_404(
                SimulateEvalConfig,
                id=eval_config_id,
                run_test=run_test,
                deleted=False,
            )

            run = validated.get("run", False)
            # On a harness run test that keeps no recordings, an eval reading
            # one is neither saved nor graded, as the environments API refuses
            # it. Asked before the save, so a refusal writes nothing.
            artifact_level = harness_artifact_level(run_test.id)
            eval_name = eval_config.name or "This evaluation"

            def keeps_what_it_reads(edited):
                if run or "mapping" in validated:
                    require_recording_if_mapped(
                        eval_name, edited.mapping, artifact_level
                    )

            try:
                update_eval_config(
                    eval_config,
                    validated,
                    organization=user_organization,
                    workspace=getattr(request, "workspace", None),
                    before_save=keeps_what_it_reads,
                )
            except (EvalConfigEditRefused, EvalSelectionRefused) as refused:
                return self._gm.bad_request(str(refused))

            # If run is True, trigger rerun on the specified test execution
            # (Phase 0.2: test_execution_id required check moved to EvalConfigUpdateRequestSerializer.validate())
            if run:
                test_execution_id = validated.get("test_execution_id")

                # Get the specific test execution and verify it belongs to the run_test
                test_execution = get_object_or_404(
                    TestExecution,
                    id=test_execution_id,
                    run_test=run_test,
                )

                # Verify test execution is COMPLETED
                if test_execution.status not in [
                    TestExecution.ExecutionStatus.COMPLETED,
                    TestExecution.ExecutionStatus.CANCELLED,
                    TestExecution.ExecutionStatus.FAILED,
                ]:
                    return self._gm.bad_request(
                        "Only test executions with COMPLETED, CANCELLED, or FAILED status can have evaluations rerun"
                    )

                # Get all call executions from this test execution
                call_executions = CallExecution.objects.filter(
                    test_execution=test_execution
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

                # Bulk update eval_started flag and initialize eval_outputs for all call executions
                call_executions_to_update = CallExecution.objects.filter(
                    id__in=call_execution_ids
                )
                call_executions_list = []
                stamped_at = timezone.now()
                for call_execution in call_executions_to_update:
                    # Provider-agnostic eval flags live in call_metadata
                    call_execution.call_metadata = call_execution.call_metadata or {}
                    call_execution.call_metadata["eval_started"] = True
                    call_execution.call_metadata["eval_completed"] = False
                    # The placeholder's scoring clock starts at this dispatch,
                    # not at the call's own, possibly old, completion.
                    stamp_eval_queued(
                        call_execution.call_metadata,
                        eval_config_ids_str,
                        now=stamped_at,
                    )

                    # Initialize eval_outputs for the updated eval config
                    if not call_execution.eval_outputs:
                        call_execution.eval_outputs = {}

                    # Set placeholder values for the eval config that will be rerun. A harness result is held
                    # in its placeholder, so a rerun that ends without a verdict of its own puts it back.
                    key = str(eval_config.id)
                    call_execution.eval_outputs[key] = pending_placeholder(
                        call_execution.eval_outputs.get(key)
                    )

                    call_executions_list.append(call_execution)

                if call_executions_list:
                    CallExecution.objects.bulk_update(
                        call_executions_list, ["call_metadata", "eval_outputs"]
                    )
                    logger.info(
                        f"Bulk updated eval_started flag and initialized eval_outputs for "
                        f"{len(call_executions_list)} call executions with eval config {eval_config.id}"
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

        except Exception as e:
            logger.exception(f"Error in updating the evaluation config: {str(e)}")
            traceback.print_exc()
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_UPDATE_EVALUATION_AND_PROCESS")
            )


def _covered_scenario_count(run_test) -> int:
    """How many distinct scenarios the run test's executions have covered, over every execution.

    A harness run keeps its scenarios as ``selected_scenario_keys``: its
    ``scenario_ids`` all point at the one dataset row the environment maps to,
    so they would count as a single scenario. Runs without keys are native
    runs, where each entry in ``scenario_ids`` is a scenario of its own.
    """
    covered: set[str] = set()
    rows = (
        user_executions()
        .filter(run_test=run_test)
        .values_list("scenario_ids", "execution_metadata__selected_scenario_keys")
    )
    for scenario_ids, keys in rows:
        covered.update(str(item) for item in (keys or scenario_ids or []))
    return len(covered)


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


def _execution_summaries(request, run_test, status_filter: str) -> Response:
    """A page of the run test's executions, newest first, as id, status and pins."""
    executions = (
        user_executions()
        .filter(run_test=run_test)
        .only("id", "status", "created_at")
        .order_by("-created_at")
    )
    if status_filter:
        executions = executions.filter(status=status_filter)
    paginator = ExtendedPageNumberPagination()
    page = paginator.paginate_queryset(executions, request)
    labels = run_version_labels([execution.id for execution in page])
    return paginator.get_paginated_response(
        [
            {
                "id": str(execution.id),
                "status": execution.status.title(),
                **_version_labels(labels, execution.id),
            }
            for execution in page
        ]
    )


class RunTestExecutionsView(APIView):
    """
    API View to get test execution data for a specific run test with search and pagination
    """

    permission_classes = [IsAuthenticated]

    @swagger_auto_schema(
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
        - limit: number of items per page (default: 10)
        - page: page number (default: 1)
        - summary: when true, each item carries only id, status and the pinned
          versions, without reading the calls; search does not apply
        """
        try:
            # Get the organization of the logged-in user
            user_organization = (
                getattr(request, "organization", None) or request.user.organization
            )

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
            test_executions = (
                user_executions()
                .filter(run_test=run_test)
                .select_related(
                    "agent_definition",
                    "agent_version",
                )
                .prefetch_related("calls")
                .annotate(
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

                # Search in status
                status_filtered_ids = test_executions.filter(
                    models.Q(status__regex=pattern)
                ).values_list("id", flat=True)

                # Search in scenario names by getting scenario IDs and filtering
                matching_scenario_ids = {
                    str(sid)
                    for sid in Scenarios.objects.filter(
                        name__regex=pattern, deleted=False
                    ).values_list("id", flat=True)
                }

                # Get test executions that have any of the matching scenarios in their scenario_ids
                # Use a more efficient approach - filter in DB where possible
                scenario_filtered_ids = []
                if matching_scenario_ids:
                    # Only iterate over executions if we have matching scenarios
                    for execution_id, scenario_ids in test_executions.values_list(
                        "id", "scenario_ids"
                    ):
                        if scenario_ids and any(
                            str(scenario_id) in matching_scenario_ids
                            for scenario_id in scenario_ids
                        ):
                            scenario_filtered_ids.append(execution_id)

                # Combine both filter results
                combined_ids = list(
                    set(list(status_filtered_ids) + scenario_filtered_ids)
                )
                test_executions = test_executions.filter(id__in=combined_ids)

            # Apply status filter if provided
            if status_filter:
                test_executions = test_executions.filter(status=status_filter)

            # Order by creation date (newest first)
            test_executions = test_executions.order_by("-created_at")

            # Apply pagination
            paginator = ExtendedPageNumberPagination()
            result_page = paginator.paginate_queryset(test_executions, request)

            # Batch fetch scenario names for all executions in one query
            all_scenario_ids = set()
            for te in result_page:
                if te.scenario_ids:
                    all_scenario_ids.update(te.scenario_ids)

            scenario_names_map = {}
            if all_scenario_ids:
                scenarios_qs = Scenarios.objects.filter(
                    id__in=all_scenario_ids, deleted=False
                ).values("id", "name")
                scenario_names_map = {str(s["id"]): s["name"] for s in scenarios_qs}

            # Batch fetch agent turn counts for all executions in one query
            execution_ids = [te.id for te in result_page]
            hosted_jobs = {
                job.test_execution_id: job.id
                for job in HostedHarnessJob.no_workspace_objects.filter(
                    test_execution_id__in=execution_ids
                ).only("id", "test_execution_id")
            }
            outcome_counts = receipt_outcome_counts(hosted_jobs.values())
            # Keep receipt-only fields for older clients; the Runs table reads
            # the same live-evaluation outcomes and denominator as v3 detail.
            outcome_summaries = run_outcome_summaries(
                [execution for execution in result_page if execution.id in hosted_jobs]
            )
            specs = live_eval_specs_by_run_test(
                {one.run_test_id for one in result_page or []}
            )
            trials = trial_passes(result_page or [], specs)
            scenario_rollups = scenario_summaries(result_page or [], trials, specs)
            from simulate.services.run_results_v3_page import graded_passes

            graded = graded_passes(list(result_page or []))
            agent_turn_counts = {}
            chat_duration_map = {}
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
            version_labels = run_version_labels(
                [test_execution.id for test_execution in result_page]
            )
            stops = stop_summaries(
                test_execution.id for test_execution in result_page or []
            )
            unfinished = unfinished_summaries(list(result_page or []))

            for test_execution in result_page:
                # Use annotated values instead of querying
                # For prompt-based sims, use chat message timestamps (covers old data without duration_seconds)
                if run_test.source_type == RunTest.SourceTypes.PROMPT:
                    duration = chat_duration_map.get(
                        str(test_execution.id),
                        test_execution.duration_seconds or 0,
                    )
                else:
                    duration = test_execution.duration_seconds or 0
                total_calls = test_execution._total_calls or 0
                completed_calls = test_execution._completed_calls or 0
                pending_calls = test_execution._pending_calls or 0
                failed_calls = test_execution._failed_calls or 0
                queued_calls = test_execution._queued_calls or 0
                connected_calls = test_execution._connected_calls or 0
                avg_response_time_ms = test_execution._avg_response_time_ms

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
                        named = run_agent_version(test_execution)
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
                        "outcome_summary": outcome_summaries.get(test_execution.id),
                        "outcome_passed": (
                            outcome_counts.get(hosted_jobs[test_execution.id], {}).get(
                                "passed", 0
                            )
                            if test_execution.id in hosted_jobs
                            else None
                        ),
                        "outcome_failed": (
                            sum(
                                outcome_counts.get(
                                    hosted_jobs[test_execution.id], {}
                                ).get(status, 0)
                                for status in ("failed", "errored")
                            )
                            if test_execution.id in hosted_jobs
                            else None
                        ),
                        "outcome_skipped": (
                            outcome_counts.get(hosted_jobs[test_execution.id], {}).get(
                                "skipped", 0
                            )
                            if test_execution.id in hosted_jobs
                            else None
                        ),
                        **trials[test_execution.id],
                        **scenario_rollups[test_execution.id],
                        **graded[test_execution.id],
                        **_version_labels(version_labels, test_execution.id),
                        "stop": stops.get(str(test_execution.id)),
                        "unfinished": unfinished.get(test_execution.id),
                    }
                )

            # Return paginated response with execution data
            execution_serializer = TestExecutionItemResponseSerializer(
                execution_data, many=True
            )
            response = paginator.get_paginated_response(execution_serializer.data)
            # Over every execution, not the page, so the runs summary header can
            # say how many scenarios all runs together have covered.
            response.data["covered_scenario_count"] = _covered_scenario_count(run_test)
            return response

        except Http404:
            return _gm.not_found("Run test not found.")
        except APIException:
            raise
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
            user_organization = (
                getattr(request, "organization", None) or request.user.organization
            )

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
                    RunTest, id=item_id, organization=user_organization, deleted=False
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
                    | models.Q(scenario__name__regex=pattern)
                )

            # Apply status filter if provided
            if status_filter:
                call_executions = call_executions.filter(status=status_filter)

            # Order by updated date (newest/most recently rerun first)
            call_executions = call_executions.order_by("-updated_at")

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
            for call_execution in call_executions:
                for eval_config_id, eval_data in iter_live_eval_outputs(
                    call_execution.eval_outputs, live_eval_config_ids
                ):
                    eval_name = eval_data.get("name", f"Eval_{eval_config_id}")
                    eval_columns.add(eval_name)

            # Get all unique tool output names from tool_outputs to create dynamic columns
            tool_columns = set()
            for call_execution in call_executions:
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

            # Create a CSV writer
            writer = csv.DictWriter(response, fieldnames=fieldnames)

            # Write the header
            writer.writeheader()

            # Write data rows
            for call_execution in call_executions:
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
                    "Scenario": call_execution.scenario.name,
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
                    row_data[eval_name] = str(eval_output)
                    row_data[f"{eval_name}_reason"] = str(eval_reason)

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
                        row_data[tool_name] = str(tool_value)
                        row_data[f"{tool_name}_reason"] = str(tool_reason)

                if not export_keeps_recordings:
                    # Every column, not only the audio URL: an eval or tool
                    # output or reason may quote one of the call's own
                    # recordings, and is served without it.
                    call_urls = recording_urls_in(call_recording_source(call_execution))
                    row_data = {
                        column: text_without_recordings(value, call_urls)
                        for column, value in row_data.items()
                    }

                writer.writerow(row_data)

            return response

        except Http404:
            return self.gm.not_found("Export source not found")
        except Exception as e:
            return self.gm.internal_server_error_response(
                f"Failed to export data: {str(e)}"
            )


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
            user_organization = (
                getattr(request, "organization", None) or request.user.organization
            )
            execution_id = request.validated_query_data.get("execution_id")

            run_test = get_object_or_404(
                RunTest,
                run_test_workspace_filter(request),
                id=run_test_id,
                organization=user_organization,
                deleted=False,
            )
            eval_configs = _get_eval_configs_with_template(run_test)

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
            user_organization = (
                getattr(request, "organization", None) or request.user.organization
            )

            execution_ids = request.validated_query_data["execution_ids"]

            run_test = get_object_or_404(
                RunTest,
                run_test_workspace_filter(request),
                id=run_test_id,
                organization=user_organization,
                deleted=False,
            )

            eval_configs = _get_eval_configs_with_template(run_test)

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
            organization = (
                getattr(request, "organization", None) or request.user.organization
            )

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
            organization = (
                getattr(request, "organization", None) or request.user.organization
            )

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
            organization = (
                getattr(request, "organization", None) or request.user.organization
            )

            test_execution = get_object_or_404(
                user_executions(),
                run_test_workspace_filter(request, "run_test"),
                id=test_execution_id,
                run_test__organization=organization,
                run_test__deleted=False,
            )

            optimiser = test_execution.agent_optimiser
            if optimiser is None or optimiser.latest_run is None:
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
            organization = (
                getattr(request, "organization", None) or request.user.organization
            )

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
                waiting = analysis_on_its_way(test_execution.agent_optimiser)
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

                run = create_optimiser_run_for_test_execution(test_execution, optimiser)

            if run:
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


def _save_eval_snapshot(call_execution):
    """Save a snapshot of evaluation data only (for eval_only reruns)"""
    eval_snapshot(call_execution).save()


def _restore_eval_only_rerun_state(call_execution_ids, dispatch_error_message):
    """Put calls back from their eval-only snapshots after the rerun's dispatch failed.

    A slot gets its old row back only while it is as the rerun left it, empty: anything in it now was written since
    (a verdict of a job the dispatch started after all, another request's placeholder) and stays. A job still
    running saves its own copy of the call's verdicts and writes over what is restored here."""
    with transaction.atomic():
        calls = (
            CallExecution.objects.select_for_update()
            .filter(id__in=call_execution_ids)
            .order_by("id")
        )
        for call_execution in calls:
            snapshot = (
                CallExecutionSnapshot.objects.filter(
                    call_execution=call_execution,
                    rerun_type=CallExecutionSnapshot.RerunType.EVAL_ONLY,
                )
                .order_by("-created_at")
                .first()
            )
            outputs = call_execution.eval_outputs
            outputs = dict(outputs) if isinstance(outputs, dict) else {}
            if snapshot:
                for key, row in (snapshot.eval_outputs or {}).items():
                    if not outputs.get(key):
                        outputs[key] = row
            call_execution.eval_outputs = outputs

            metadata = call_execution.call_metadata
            metadata = dict(metadata) if isinstance(metadata, dict) else {}
            # A placeholder's writer set both flags with it; a call with a pending slot is not complete.
            if not any(is_pending_placeholder(row) for row in outputs.values()):
                metadata["eval_started"] = bool(outputs)
                metadata["eval_completed"] = bool(outputs)
            metadata["rerun_dispatch_failed"] = RERUN_DISPATCH_FAILED
            call_execution.call_metadata = metadata
            call_execution.save(update_fields=["eval_outputs", "call_metadata"])


def _reset_for_hosted_rerun(test_execution, call_execution) -> None:
    """Reset one call for a hosted rerun and hand that call alone to the hosted
    runner. One transaction under the execution's row lock, the lock ALK /batch
    allocation takes first, then the call's: no batch sees the call reset and
    claimable before it is the hosted runner's. The execution's other calls,
    and who records them, are left as they are."""
    from simulate.services.alk_simulate_ingestion import (
        HOSTED_RUNNER_RESULT_SINK,
        with_result_sink,
    )

    with transaction.atomic():
        TestExecution.no_workspace_objects.select_for_update().get(id=test_execution.id)
        clear_call_for_rerun(call_execution)
        call_execution.call_metadata = with_result_sink(
            call_execution.call_metadata, HOSTED_RUNNER_RESULT_SINK
        )
        call_execution.status = CallExecution.CallStatus.PENDING
        call_execution.save(update_fields=["call_metadata", "status", "updated_at"])


_PROMPT_RERUN_NEEDS_VERSION = "Select a prompt version, then re-run this simulation."
# The sentence a first run of the same simulation is refused with.
_PROMPT_RERUN_VERSION_DELETED = (
    "Prompt version has been deleted. Please update the simulation with a valid "
    "version."
)
_PROMPT_CALL_STILL_RUNNING = "This call is still running. Re-run it after it finishes."


def _selected_prompt_version_runs(run_test) -> bool:
    """Whether the version the simulation has selected can still run.

    These are the terms a queued call's version is loaded with when the call
    runs, so a re-run is refused before anything is reset instead of each
    re-queued call failing once it runs.
    """
    return PromptVersion.no_workspace_objects.filter(
        id=run_test.prompt_version_id,
        original_template_id=run_test.prompt_template_id,
        original_template__organization_id=run_test.organization_id,
        original_template__deleted=False,
        deleted=False,
    ).exists()


def _refuse_prompt_call_in_conversation(call_execution) -> None:
    """Leave a prompt-based call alone while its conversation is still running.

    Its chat task checks the call's status only between turns, so a reset
    under it would let the old conversation go on writing to the re-queued
    call, or run a second conversation on it once the dispatcher claims it.
    """
    if call_execution.status == CallExecution.CallStatus.ONGOING:
        logger.info(
            "prompt_chat_rerun_refused",
            reason="status_ongoing",
            call_execution_id=str(call_execution.id),
        )
        raise ValueError(_PROMPT_CALL_STILL_RUNNING)


def _record_selected_prompt_version(call_execution, run_test) -> None:
    """Re-queue a prompt-based call on the version its simulation has selected.

    A re-run a person starts runs the simulation's selected version, and the
    call's row records it. Calls still queued from a run in flight keep the
    version recorded when they were queued.
    """
    if run_test.source_type != RunTest.SourceTypes.PROMPT:
        return
    if run_test.prompt_version_id is None:
        raise ValueError(_PROMPT_RERUN_NEEDS_VERSION)
    if not isinstance(call_execution.call_metadata, dict):
        call_execution.call_metadata = {}
    call_execution.call_metadata["prompt_version_id"] = str(run_test.prompt_version_id)


def _clear_prompt_chat_attempt(call_execution) -> None:
    """Drop transient state while retaining receipts and provider-turn history."""
    preserve_unjournaled_prompt_chat(call_execution)
    PromptChatUsage.from_call(call_execution).detach_recorded_usage(call_execution)
    for key in (
        PROMPT_CHAT_CLAIM_KEY,
        PROMPT_CHAT_LEGACY_KEY,
        PROMPT_CHAT_USAGE_RUN_KEY,
        PROMPT_CHAT_TERMINAL_KEY,
        "chat_session_id",
        "vapi_chat_session_id",
    ):
        call_execution.call_metadata.pop(key, None)


def _clear_prompt_chat_messages(call_execution_ids) -> None:
    """Drop the previous conversation of prompt-based calls that run again.

    The conversation loop and metrics read the stored messages, so a rerun
    starts with none. The old claim's usage ledger is independent of them.
    """
    ChatMessageModel.no_workspace_objects.filter(
        call_execution_id__in=call_execution_ids
    ).delete()
    SDKPromptChatSend.objects.filter(call_execution_id__in=call_execution_ids).delete()


def _queue_prompt_rerun(test_execution, call_count: int) -> None:
    """Leave re-queued prompt-based calls to the prompt chat dispatcher.

    The calls wait as REGISTERED, as a first run leaves them. The dispatcher
    claims and runs them, and the chat monitor settles the run once they
    finish, so no call workflow is started and the run stays open to it.
    """
    test_execution.status = TestExecution.ExecutionStatus.RUNNING
    test_execution.picked_up_by_executor = False
    if not test_execution.execution_metadata:
        test_execution.execution_metadata = {}
    test_execution.execution_metadata.pop("rerun_dispatch_failed", None)
    test_execution.save()
    logger.info(
        "prompt_rerun_queued",
        test_execution_id=str(test_execution.id),
        call_execution_count=call_count,
    )


def _create_rerun_call_execution(call_execution):
    """Create new CreateCallExecution for rerun"""

    # Get the original call data from metadata
    call_metadata = call_execution.call_metadata or {}
    phone_number = call_execution.phone_number
    system_prompt = call_metadata.get("dynamic_prompt") or call_metadata.get(
        "base_prompt", ""
    )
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
        "base_prompt": call_metadata.get("base_prompt"),
        "dynamic_prompt": call_metadata.get("dynamic_prompt"),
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


def _rerun_call_executions(call_executions, rerun_type):
    """
    Process rerun for a list of call executions.
    Returns (successful_reruns, failed_reruns, has_pending_calls, has_pending_evals)
    """
    successful_reruns = []
    failed_reruns = []
    has_pending_calls = False
    has_pending_evals = False

    for call_execution in call_executions:
        try:
            if rerun_type == "eval_only":
                _save_eval_snapshot(call_execution)

                call_execution.eval_outputs = kept_on_eval_rerun(
                    call_execution.eval_outputs
                )
                call_execution.call_metadata = call_execution.call_metadata or {}
                call_execution.call_metadata["eval_started"] = False
                call_execution.call_metadata["eval_completed"] = False
                call_execution.save()

                _run_simulate_evaluations_task.apply_async(
                    args=(str(call_execution.id),)
                )

                has_pending_evals = True
                logger.info(
                    f"Rerunning evaluations for call execution {call_execution.id}"
                )

            else:  # call_and_eval
                clear_call_for_rerun(call_execution)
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

    return successful_reruns, failed_reruns, has_pending_calls, has_pending_evals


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


def _historically_hosted_execution(test_execution) -> bool:
    """Stored provenance, independent of today's agent eligibility/switches.

    New executions carry an execution-level marker. Older hosted executions
    have ALK-precreated/claimed call rows (the key's presence, even False, is
    evidence), or the exact saved simulation-runner rerun workflow id. Keep
    this distinct from eligibility so a disabled voice route cannot go native.
    """
    metadata = test_execution.execution_metadata or {}
    if metadata.get("hosted_runner") is True:
        return True
    if metadata.get("active_rerun_workflow_id") == f"sim-runner-{test_execution.id}":
        return True
    return test_execution.calls.filter(
        call_metadata__has_key="alk_batch_claimed"
    ).exists()


def _hosted_rerun_disabled(test_execution, *, eligible=None) -> bool:
    if eligible is None:
        eligible = _hosted_execution_eligible(test_execution.run_test, test_execution)
    return (eligible or _historically_hosted_execution(test_execution)) and (
        not bool(getattr(app_settings, "HOSTED_RUNNER_ENABLED", False)) or not eligible
    )


def _hosted_record_provenance(test_execution) -> None:
    # Persist before clearing the call metadata that proves legacy provenance.
    metadata = dict(test_execution.execution_metadata or {})
    if metadata.get("hosted_runner") is not True:
        metadata["hosted_runner"] = True
        test_execution.execution_metadata = metadata
        test_execution.save(update_fields=["execution_metadata"])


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
        "version_not_runnable",
        "run_limit_unpriced",
        "run_limit_unavailable",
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
    if not bool(getattr(app_settings, "HOSTED_RUNNER_ENABLED", False)):
        # Fail closed, never redirect a hosted execution into native dispatch.
        raise ValueError(
            "Hosted simulation reruns are disabled. Try again when the hosted runner is enabled."
        )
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
    mode = resolve_runner_mode(run_test.agent_definition, agent_version)
    if mode != "chat" and not bool(
        getattr(app_settings, "HOSTED_RUNNER_VOICE_ENABLED", False)
    ):
        raise ValueError(
            "Hosted simulation reruns are disabled. Try again when the hosted runner is enabled."
        )
    return start_simulation_runner_workflow(
        test_execution_id=str(test_execution.id),
        run_test_id=str(run_test.id),
        org_id=str(run_test.organization_id),
        scenario_ids=scenario_ids,
        mode=mode,
        simulator_id=(
            str(test_execution.simulator_agent_id)
            if test_execution.simulator_agent_id
            else None
        ),
        call_execution_ids=list(call_execution_ids or []),
    )


class CallExecutionRerunView(APIView):
    """
    API View to handle bulk call execution rerun requests
    """

    permission_classes = [IsAuthenticated]

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self._gm = GeneralMethods()

    @validated_request(
        request_serializer=CallExecutionRerunSerializer,
        responses={
            200: RerunCallsResponseSerializer,
            202: RerunCallsResponseSerializer,
            400: ErrorResponseSerializer,
            404: ErrorResponseSerializer,
            409: RunLimitRefusalSerializer,
            422: RunLimitRefusalSerializer,
            500: ErrorResponseSerializer,
            503: ErrorResponseSerializer,
        },
        reject_unknown_fields=True,
    )
    def post(self, request, test_execution_id):
        """
        Rerun multiple call executions (either evaluation only or call + evaluation)

        Args:
            test_execution_id: UUID of the TestExecution containing the calls to rerun
        """
        try:
            # Get the organization of the logged-in user
            user_organization = (
                getattr(request, "organization", None) or request.user.organization
            )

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

            # Hosted executions re-run through the simulation runner, not the
            # native CallExecutionWorkflow (call_and_eval only; eval_only reruns
            # just re-score existing transcripts). Pass this execution so the
            # eligibility check resolves the same pinned version the rerun
            # dispatch/builder will.
            is_hosted = _hosted_execution_eligible(
                test_execution.run_test, test_execution
            )

            repository_job_id = _repository_harness_job_id(test_execution)

            if (
                rerun_type == "call_and_eval"
                and not repository_job_id
                and _hosted_rerun_disabled(test_execution, eligible=is_hosted)
            ):
                return self._gm.bad_request(
                    "Hosted simulation reruns are disabled. Try again when the hosted runner is enabled."
                )

            prompt_rerun = False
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
            elif (
                rerun_type == "call_and_eval"
                and test_execution.run_test.source_type == RunTest.SourceTypes.PROMPT
            ):
                if test_execution.run_test.prompt_version_id is None:
                    # A re-run runs the version the simulation has selected now.
                    return self._gm.bad_request(_PROMPT_RERUN_NEEDS_VERSION)
                if not _selected_prompt_version_runs(test_execution.run_test):
                    return self._gm.bad_request(_PROMPT_RERUN_VERSION_DELETED)
                # Its calls go back to the prompt chat dispatcher, as on a first run.
                prompt_rerun = True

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

                    rerun_ids = [call.id for call in call_executions]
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
                        "test_execution_id": str(test_execution.id),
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

            if is_hosted and rerun_type == "call_and_eval":
                _hosted_record_provenance(test_execution)

            # Process each call execution
            successful_reruns = []
            failed_reruns = []
            has_pending_calls = False
            has_pending_evals = False
            pre_rerun_status = test_execution.status
            # An eval-only child grades every runnable config of the run.
            rerun_eval_ids = (
                runnable_eval_config_ids(test_execution.run_test_id)
                if rerun_type == "eval_only"
                else []
            )

            is_prompt = getattr(test_execution.run_test, "source_type", None) == RunTest.SourceTypes.PROMPT
            for call_execution in call_executions:
                try:
                    if rerun_type == "eval_only":
                        with transaction.atomic() if is_prompt else nullcontext():
                            if is_prompt:
                                call_execution.refresh_from_db(
                                    from_queryset=CallExecution.objects.select_for_update()
                                )
                            # Save eval-only snapshot before clearing
                            self._save_eval_snapshot(call_execution)

                            # Rerun evaluations only - clear eval data and reset status
                            call_execution.eval_outputs = {}

                            call_execution.call_metadata = (
                                call_execution.call_metadata or {}
                            )
                            call_execution.call_metadata["eval_started"] = False
                            call_execution.call_metadata["eval_completed"] = False
                            # Its scoring clock starts here, not at the call's old
                            # completion, so the coordinator's wait is not a timeout.
                            stamp_eval_queued(
                                call_execution.call_metadata,
                                rerun_eval_ids,
                                now=timezone.now(),
                            )
                            call_execution.save()

                        # Evals will be handled by RerunCoordinatorWorkflow below
                        has_pending_evals = True
                        logger.info(
                            f"Rerunning evaluations for call execution {call_execution.id}"
                        )

                    else:  # call_and_eval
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
                        elif prompt_rerun:
                            self._reset_prompt_chat_for_rerun(
                                call_execution, test_execution.run_test
                            )
                        else:
                            # The reset and the queue record land together, so
                            # the call is never reset without its queue record.
                            with transaction.atomic():
                                self._clear_call_execution_data(
                                    call_execution, test_execution.run_test
                                )
                                # Native path only: prepare_call reads
                                # CreateCallExecution for system_prompt /
                                # voice_settings / phone. The hosted runner ignores
                                # it and drives the released SDK instead.
                                _create_rerun_call_execution(call_execution)

                        if not prompt_rerun:
                            # Other calls are launched via the Temporal coordinator.
                            call_execution.status = CallExecution.CallStatus.PENDING
                            call_execution.save()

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
                if rerun_type == "eval_only" and has_pending_evals:
                    # Launch or merge into RerunCoordinatorWorkflow for eval-only reruns
                    try:
                        rerun_result = rerun_call_executions(
                            test_execution_id=str(test_execution.id),
                            call_execution_ids=successful_reruns,
                            org_id=str(user_organization.id),
                            workspace_id=workspace_id_str,
                            eval_only=True,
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

                    # Store workflow info in execution_metadata
                    if not test_execution.execution_metadata:
                        test_execution.execution_metadata = {}

                    if dispatch_error_message:
                        _restore_eval_only_rerun_state(
                            successful_reruns, dispatch_error_message
                        )
                        test_execution.status = pre_rerun_status
                        test_execution.picked_up_by_executor = False
                        test_execution.execution_metadata["rerun_dispatch_failed"] = (
                            dispatch_error_message
                        )
                    else:
                        # Update status to EVALUATING since Temporal is executing evals
                        test_execution.status = TestExecution.ExecutionStatus.EVALUATING
                        test_execution.picked_up_by_executor = True
                        test_execution.execution_metadata.pop(
                            "rerun_dispatch_failed", None
                        )

                    # Store active workflow ID for merge strategy (only if new workflow started)
                    if not dispatch_error_message and not rerun_result.get("merged"):
                        test_execution.execution_metadata[
                            "active_rerun_workflow_id"
                        ] = rerun_result.get("workflow_id")

                    test_execution.save()

                    merged_info = " (merged)" if rerun_result.get("merged") else ""
                    logger.info(
                        f"Launched RerunCoordinatorWorkflow (eval_only){merged_info} {rerun_result.get('workflow_id')} "
                        f"for test execution {test_execution.id}"
                    )

                elif prompt_rerun and has_pending_calls:
                    # No call workflow: the prompt chat dispatcher runs the calls.
                    _queue_prompt_rerun(test_execution, len(successful_reruns))

                elif rerun_type == "call_and_eval" and has_pending_calls:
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

                    # Store workflow info in execution_metadata
                    if not test_execution.execution_metadata:
                        test_execution.execution_metadata = {}

                    if dispatch_error_message:
                        now = timezone.now()
                        CreateCallExecution.objects.filter(
                            call_execution_id__in=successful_reruns
                        ).delete()
                        end_calls_with_reason(
                            CallExecution.objects.filter(id__in=successful_reruns),
                            RERUN_DISPATCH_FAILED,
                            EndedReasonSource.FIXED,
                            status=CallExecution.CallStatus.FAILED,
                            completed_at=now,
                            ended_at=now,
                            updated_at=now,
                        )
                        test_execution.status = TestExecution.ExecutionStatus.FAILED
                        test_execution.picked_up_by_executor = False
                        test_execution.execution_metadata["rerun_dispatch_failed"] = (
                            dispatch_error_message
                        )
                    else:
                        # Update status to RUNNING since Temporal is executing
                        test_execution.status = TestExecution.ExecutionStatus.RUNNING
                        test_execution.picked_up_by_executor = True
                        test_execution.execution_metadata.pop(
                            "rerun_dispatch_failed", None
                        )

                    # Store active workflow ID for merge strategy (only if new workflow started)
                    if not dispatch_error_message and not rerun_result.get("merged"):
                        test_execution.execution_metadata[
                            "active_rerun_workflow_id"
                        ] = rerun_result.get("workflow_id")

                    test_execution.save()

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
                    else f"Bulk call execution rerun prepared and initiated successfully ({rerun_type})"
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

    @transaction.atomic
    def _reset_prompt_chat_for_rerun(
        self, call_execution: CallExecution, run_test: RunTest
    ) -> None:
        # Reset only the locked version of the row: an attempt may have just
        # appended a receipt or recorded that the publisher acknowledged it.
        call_execution.refresh_from_db(
            from_queryset=CallExecution.objects.select_for_update()
        )
        _refuse_prompt_call_in_conversation(call_execution)
        self._clear_call_execution_data(call_execution, run_test)
        _clear_prompt_chat_messages([call_execution.id])
        call_execution.status = CallExecution.CallStatus.REGISTERED
        call_execution.save(update_fields=["status"])

    def _clear_call_execution_data(
        self, call_execution: CallExecution, run_test: RunTest
    ):
        """Clear all call execution data for rerun"""

        _record_selected_prompt_version(call_execution, run_test)

        # Create snapshot of current state before clearing
        CallExecutionSnapshot.objects.create(
            call_execution=call_execution,
            rerun_type=CallExecutionSnapshot.RerunType.CALL_AND_EVAL,
            service_provider_call_id=call_execution.service_provider_call_id,
            status=call_execution.status,
            started_at=call_execution.started_at,
            completed_at=call_execution.completed_at,
            ended_at=call_execution.ended_at,
            duration_seconds=call_execution.duration_seconds,
            recording_url=call_execution.recording_url,
            cost_cents=call_execution.cost_cents,
            stt_cost_cents=call_execution.stt_cost_cents,
            llm_cost_cents=call_execution.llm_cost_cents,
            tts_cost_cents=call_execution.tts_cost_cents,
            vapi_cost_cents=call_execution.vapi_cost_cents,
            call_summary=call_execution.call_summary,
            ended_reason=call_execution.ended_reason,
            overall_score=call_execution.overall_score,
            response_time_ms=call_execution.response_time_ms,
            assistant_id=call_execution.assistant_id,
            customer_number=call_execution.customer_number,
            call_type=call_execution.call_type,
            analysis_data=call_execution.analysis_data,
            evaluation_data=call_execution.evaluation_data,
            message_count=call_execution.message_count,
            transcript_available=call_execution.transcript_available,
            recording_available=call_execution.recording_available,
            eval_outputs=call_execution.eval_outputs,
            tool_outputs=call_execution.tool_outputs,
            provider_call_data=call_execution.provider_call_data,
            avg_agent_latency_ms=call_execution.avg_agent_latency_ms,
            user_interruption_count=call_execution.user_interruption_count,
            user_interruption_rate=call_execution.user_interruption_rate,
            user_wpm=call_execution.user_wpm,
            bot_wpm=call_execution.bot_wpm,
            talk_ratio=call_execution.talk_ratio,
            ai_interruption_count=call_execution.ai_interruption_count,
            ai_interruption_rate=call_execution.ai_interruption_rate,
            avg_stop_time_after_interruption_ms=call_execution.avg_stop_time_after_interruption_ms,
            conversation_metrics_data=call_execution.conversation_metrics_data,
            transcripts=list(
                call_execution.transcripts.values(
                    "speaker_role",
                    "content",
                    "start_time_ms",
                    "end_time_ms",
                    "confidence_score",
                )
            ),
        )

        # Clear existing transcripts
        call_execution.transcripts.all().delete()
        call_execution.reset_to_default(save=False)
        if getattr(run_test, "source_type", None) == RunTest.SourceTypes.PROMPT:
            _clear_prompt_chat_attempt(call_execution)
        call_execution.save()

    def _save_eval_snapshot(self, call_execution):
        """Save a snapshot of evaluation data only (for eval_only reruns)"""
        eval_snapshot(call_execution).save()


class TestExecutionRerunView(APIView):
    """
    API View to handle bulk test execution rerun requests.
    Reruns all call executions for each specified test execution.
    """

    permission_classes = [IsAuthenticated]

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self._gm = GeneralMethods()

    @transaction.atomic
    def _prepare_call_executions_for_rerun_bulk(
        self,
        call_executions,
        rerun_type: str,
        run_test: RunTest,
        *,
        prompt_rerun: bool = False,
    ) -> tuple[list[str], list[dict]]:
        """
        Prepare call executions for rerun using bulk operations.

        This is an optimized version that uses bulk_create and bulk_update
        instead of individual save() calls. For large datasets, this reduces
        database round trips from O(2N) to O(4) regardless of N.

        Args:
            call_executions: QuerySet of CallExecution objects to prepare
            rerun_type: Either "eval_only" or "call_and_eval"
            run_test: The RunTest every one of the call executions belongs to
            prompt_rerun: Whether the calls go back to the prompt chat dispatcher

        Returns:
            tuple: (successful_rerun_ids: list[str], failed_reruns: list[dict])
        """
        from simulate.models.test_execution import CallTranscript

        BATCH_SIZE = 500
        successful_reruns = []
        failed_reruns = []
        snapshots_to_create = []
        call_executions_to_update = []
        call_ids_to_delete_transcripts = []
        # Each call_and_eval call's closing attempt: its snapshot's id and how it ended, read before the reset.
        closing: dict[Any, tuple[Any, Any]] = {}

        if getattr(run_test, "source_type", None) == RunTest.SourceTypes.PROMPT:
            call_executions = call_executions.select_for_update().order_by("pk")

        # First pass: prepare all objects in memory
        rerun_eval_ids = {}
        stamped_at = timezone.now()
        for call_execution in call_executions:
            try:
                if rerun_type == "eval_only":
                    # Prepare eval-only snapshot
                    snapshots_to_create.append(eval_snapshot(call_execution))
                    # Prepare call execution updates
                    if call_execution.test_execution_id not in rerun_eval_ids:
                        rerun_eval_ids[call_execution.test_execution_id] = (
                            runnable_eval_config_ids(
                                call_execution.test_execution.run_test_id
                            )
                        )
                    call_execution.eval_outputs = kept_on_eval_rerun(
                        call_execution.eval_outputs
                    )
                    call_execution.call_metadata = call_execution.call_metadata or {}
                    call_execution.call_metadata["eval_started"] = False
                    call_execution.call_metadata["eval_completed"] = False
                    # The rerun child grades every runnable config; its scoring
                    # clock starts here, not at the call's old completion.
                    stamp_eval_queued(
                        call_execution.call_metadata,
                        rerun_eval_ids[call_execution.test_execution_id],
                        now=stamped_at,
                    )
                    call_executions_to_update.append(call_execution)
                else:
                    if prompt_rerun:
                        _refuse_prompt_call_in_conversation(call_execution)
                    # A prompt-based call re-runs on the simulation's selected version.
                    _record_selected_prompt_version(call_execution, run_test)

                    # call_and_eval: Capture transcript data before we delete them
                    transcript_data = list(
                        call_execution.transcripts.values(
                            "speaker_role",
                            "content",
                            "start_time_ms",
                            "end_time_ms",
                            "confidence_score",
                        )
                    )

                    # Prepare full snapshot with all fields
                    snapshots_to_create.append(
                        CallExecutionSnapshot(
                            call_execution=call_execution,
                            rerun_type=CallExecutionSnapshot.RerunType.CALL_AND_EVAL,
                            service_provider_call_id=call_execution.service_provider_call_id,
                            status=call_execution.status,
                            started_at=call_execution.started_at,
                            completed_at=call_execution.completed_at,
                            ended_at=call_execution.ended_at,
                            duration_seconds=call_execution.duration_seconds,
                            recording_url=call_execution.recording_url,
                            stereo_recording_url=call_execution.stereo_recording_url,
                            cost_cents=call_execution.cost_cents,
                            stt_cost_cents=call_execution.stt_cost_cents,
                            llm_cost_cents=call_execution.llm_cost_cents,
                            tts_cost_cents=call_execution.tts_cost_cents,
                            vapi_cost_cents=call_execution.vapi_cost_cents,
                            call_summary=call_execution.call_summary,
                            ended_reason=call_execution.ended_reason,
                            overall_score=call_execution.overall_score,
                            response_time_ms=call_execution.response_time_ms,
                            assistant_id=call_execution.assistant_id,
                            customer_number=call_execution.customer_number,
                            call_type=call_execution.call_type,
                            analysis_data=call_execution.analysis_data,
                            evaluation_data=call_execution.evaluation_data,
                            message_count=call_execution.message_count,
                            transcript_available=call_execution.transcript_available,
                            recording_available=call_execution.recording_available,
                            eval_outputs=call_execution.eval_outputs,
                            tool_outputs=call_execution.tool_outputs,
                            provider_call_data=call_execution.provider_call_data,
                            monitor_call_data=call_execution.monitor_call_data,
                            avg_agent_latency_ms=call_execution.avg_agent_latency_ms,
                            user_interruption_count=call_execution.user_interruption_count,
                            user_interruption_rate=call_execution.user_interruption_rate,
                            user_wpm=call_execution.user_wpm,
                            bot_wpm=call_execution.bot_wpm,
                            talk_ratio=call_execution.talk_ratio,
                            ai_interruption_count=call_execution.ai_interruption_count,
                            ai_interruption_rate=call_execution.ai_interruption_rate,
                            avg_stop_time_after_interruption_ms=call_execution.avg_stop_time_after_interruption_ms,
                            conversation_metrics_data=call_execution.conversation_metrics_data,
                            transcripts=transcript_data,
                        )
                    )

                    # Mark for transcript deletion
                    call_ids_to_delete_transcripts.append(call_execution.id)

                    # Reset all fields using the model method (without save)
                    call_execution.reset_to_default(save=False)
                    call_executions_to_update.append(call_execution)

                    if prompt_rerun:
                        _clear_prompt_chat_attempt(call_execution)
                        # Queued for the prompt chat dispatcher, the status a
                        # first run gives its calls; it reads no
                        # CreateCallExecution.
                        call_execution.status = CallExecution.CallStatus.REGISTERED
                    else:
                        # Create CreateCallExecution record for the Temporal workflow
                        _create_rerun_call_execution(call_execution)

                successful_reruns.append(str(call_execution.id))

            except Exception as e:
                logger.error(
                    f"Error preparing call execution {call_execution.id} for rerun: {str(e)}"
                )
                failed_reruns.append(
                    {"call_execution_id": str(call_execution.id), "error": str(e)}
                )

        # Second pass: bulk database operations in a single transaction
        if snapshots_to_create or call_executions_to_update:
            with transaction.atomic():
                # Bulk delete transcripts for call_and_eval mode
                if call_ids_to_delete_transcripts:
                    CallTranscript.objects.filter(
                        call_execution_id__in=call_ids_to_delete_transcripts
                    ).delete()
                    if prompt_rerun:
                        # Each call runs as a new conversation, as on a first run.
                        _clear_prompt_chat_messages(call_ids_to_delete_transcripts)

                # Bulk create all snapshots
                if snapshots_to_create:
                    CallExecutionSnapshot.objects.bulk_create(
                        snapshots_to_create, batch_size=BATCH_SIZE
                    )

                # Bulk update all call executions
                if call_executions_to_update:
                    if rerun_type != "eval_only":
                        # A worker read or a receipt may have written a call's metadata since it was loaded: lock the
                        # rows and close each attempt from what they hold now, as a single rerun does.
                        current = dict(
                            CallExecution.objects.select_for_update()
                            .filter(
                                id__in=[one.id for one in call_executions_to_update]
                            )
                            .order_by("id")
                            .values_list("id", "call_metadata")
                        )
                        for one in call_executions_to_update:
                            snapshot_id, ending = closing[one.id]
                            one.call_metadata = closed_attempt_metadata(
                                current.get(one.id),
                                call_id=one.id,
                                snapshot_id=snapshot_id,
                                ending=ending,
                            )
                    if rerun_type == "eval_only":
                        CallExecution.objects.bulk_update(
                            call_executions_to_update,
                            ["eval_outputs", "call_metadata"],
                            batch_size=BATCH_SIZE,
                        )
                    else:
                        reset_fields = CallExecution.RESET_FIELDS
                        if run_test.source_type == RunTest.SourceTypes.PROMPT:
                            # Each call's row records the version it re-runs with.
                            reset_fields = [*reset_fields, "call_metadata"]
                        CallExecution.objects.bulk_update(
                            call_executions_to_update,
                            reset_fields,
                            batch_size=BATCH_SIZE,
                        )
                        if run_test.source_type != RunTest.SourceTypes.PROMPT:
                            # The reset clears each call's previous evaluation
                            # stamps, skip state and end-reason source, as a
                            # rerun of chosen calls does; every other metadata
                            # key stays as saved.
                            ids = [call.id for call in call_executions_to_update]
                            rows = CallExecution.objects.select_for_update().filter(
                                id__in=ids
                            )
                            keys = CallExecution.RESET_METADATA_KEYS
                            for row in rows.only("id", "call_metadata"):
                                metadata = row.call_metadata or {}
                                if any(key in metadata for key in keys):
                                    for key in keys:
                                        metadata.pop(key, None)
                                    row.save(update_fields=["call_metadata"])

        return successful_reruns, failed_reruns

    @validated_request(
        request_serializer=TestExecutionRerunSerializer,
        responses={
            200: TestExecutionRerunResponseSerializer,
            400: ApiTextErrorResponseSerializer,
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
        try:
            user_organization = (
                getattr(request, "organization", None) or request.user.organization
            )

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

            # Repository-uploaded agents carry their authoritative modality in
            # the saved ALK contract. Do not apply the native AgentDefinition
            # TEXT guard to that durable harness execution.
            repository_execution = _latest_repository_harness_execution(run_test)

            prompt_rerun = False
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
            elif (
                rerun_type == "call_and_eval"
                and run_test.source_type == RunTest.SourceTypes.PROMPT
            ):
                if run_test.prompt_version_id is None:
                    # A re-run runs the version the simulation has selected now.
                    return self._gm.bad_request(_PROMPT_RERUN_NEEDS_VERSION)
                if not _selected_prompt_version_runs(run_test):
                    return self._gm.bad_request(_PROMPT_RERUN_VERSION_DELETED)
                # Its calls go back to the prompt chat dispatcher, as on a first run.
                prompt_rerun = True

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
                                    "test_execution_id": str(source_execution.id),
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

            # Refuse the entire batch before mutation, including historical
            # hosted voice executions no longer eligible under current switches.
            if rerun_type == "call_and_eval" and any(
                _hosted_rerun_disabled(execution) for execution in test_executions
            ):
                return self._gm.bad_request(
                    "Hosted simulation reruns are disabled. Try again when the hosted runner is enabled."
                )

            from simulate.temporal.client import rerun_call_executions

            results = []
            overall_success_count = 0
            overall_failure_count = 0
            dispatch_error_count = 0

            for test_execution in test_executions:
                pre_rerun_status = test_execution.status
                call_executions = CallExecution.objects.filter(
                    test_execution=test_execution
                )

                # Resolved per execution (not once for the whole batch): each
                # execution can be pinned to a different version than
                # run_test's. Resolved once here and passed in so the
                # eligibility check below doesn't resolve the ladder again.
                from simulate.services.hosted_runner import (
                    resolve_run_agent_version,
                )

                resolved_version = resolve_run_agent_version(run_test, test_execution)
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

                if is_hosted and rerun_type == "call_and_eval":
                    _hosted_record_provenance(test_execution)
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
                            call_executions,
                            rerun_type,
                            run_test,
                            prompt_rerun=prompt_rerun,
                        )
                    )
                dispatch_error_message = None

                # Start Temporal RerunCoordinatorWorkflow for this test execution
                if successful_reruns and prompt_rerun:
                    # No call workflow: the prompt chat dispatcher runs the calls.
                    _queue_prompt_rerun(test_execution, len(successful_reruns))
                elif successful_reruns:
                    active_workflow_id = None
                    if test_execution.execution_metadata:
                        active_workflow_id = test_execution.execution_metadata.get(
                            "active_rerun_workflow_id"
                        )

                    workspace_id = test_execution.run_test.workspace_id
                    workspace_id_str = str(workspace_id) if workspace_id else ""
                    eval_only = rerun_type == "eval_only"

                    dispatch_error_message = None
                    try:
                        if is_hosted and not eval_only:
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
                                eval_only=eval_only,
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
                        if eval_only:
                            _restore_eval_only_rerun_state(
                                successful_reruns, dispatch_error_message
                            )
                            test_execution.status = pre_rerun_status
                        else:
                            now = timezone.now()
                            CreateCallExecution.objects.filter(
                                call_execution_id__in=successful_reruns
                            ).delete()
                            end_calls_with_reason(
                                CallExecution.objects.filter(id__in=successful_reruns),
                                RERUN_DISPATCH_FAILED,
                                EndedReasonSource.FIXED,
                                status=CallExecution.CallStatus.FAILED,
                                completed_at=now,
                                ended_at=now,
                                updated_at=now,
                            )
                            test_execution.status = TestExecution.ExecutionStatus.FAILED
                        test_execution.picked_up_by_executor = False
                    else:
                        # Update status only after workflow dispatch starts.
                        if eval_only:
                            test_execution.status = (
                                TestExecution.ExecutionStatus.EVALUATING
                            )
                        else:
                            test_execution.status = (
                                TestExecution.ExecutionStatus.RUNNING
                            )
                        test_execution.picked_up_by_executor = True

                    if not test_execution.execution_metadata:
                        test_execution.execution_metadata = {}
                    if not dispatch_error_message:
                        test_execution.execution_metadata.pop(
                            "rerun_dispatch_failed", None
                        )
                    if not dispatch_error_message and not rerun_result.get("merged"):
                        test_execution.execution_metadata[
                            "active_rerun_workflow_id"
                        ] = rerun_result.get("workflow_id")
                    if dispatch_error_message:
                        test_execution.execution_metadata["rerun_dispatch_failed"] = (
                            dispatch_error_message
                        )

                    test_execution.save()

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

            return Response(
                {
                    "message": (
                        f"Bulk test execution rerun prepared; {dispatch_error_count} async dispatches failed and can be retried ({rerun_type})"
                        if dispatch_error_count
                        else f"Bulk test execution rerun prepared and initiated successfully ({rerun_type})"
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
            user_organization = (
                getattr(request, "organization", None) or request.user.organization
            )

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

            try:
                call_execution_count = regrade_run_evals(
                    run_test,
                    execution_ids,
                    previous_test_execution_statuses,
                    eval_config_ids,
                    harness_run=harness_run,
                    enable_tool_evaluation=enable_tool_evaluation,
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


def add_trace_details_to_call_executions(call_executions):
    """Add trace details to call executions"""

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
    spans_by_call_exec = spans_by_eval_attribute_call_execution_ids(call_execution_ids)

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
