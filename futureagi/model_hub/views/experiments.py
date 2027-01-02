# views.py
import ast
import contextlib
import copy
import hashlib
import importlib as _importlib
import io
import json
import re
import uuid
from collections import Counter, defaultdict
from datetime import UTC, datetime
from typing import Any

import pandas as pd
import structlog
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import DatabaseError, connection, transaction
from django.db.models import Count, Exists, Max, OuterRef, Prefetch, Q, QuerySet
from django.http import FileResponse, Http404
from django_filters import rest_framework as django_filters
from django_filters.rest_framework import DjangoFilterBackend
from drf_yasg import openapi
from drf_yasg.utils import swagger_auto_schema
from rest_framework import generics, status
from rest_framework.exceptions import APIException, ValidationError
from rest_framework.filters import OrderingFilter, SearchFilter
from rest_framework.permissions import IsAuthenticated
from rest_framework.renderers import JSONRenderer
from rest_framework.response import Response
from rest_framework.views import APIView
from temporalio.exceptions import TemporalError

from accounts.permissions import RefusesMcpKey
from agentcc.services.credential_headers import is_credential_header
from agentic_eval.core.utils.functions import normalize_val
from agentic_eval.core_evals.fi_utils.token_count_helper import cost_is_unknown
from model_hub.models.choices import (
    CellStatus,
    ModelChoices,
    OwnerChoices,
    SourceChoices,
    StatusType,
)
from model_hub.models.develop_dataset import (
    Cell,
    Column,
    Dataset,
    KnowledgeBaseFile,
    Row,
)
from model_hub.models.evals_metric import (
    EXTERNAL_EVAL_TYPE,
    EvalTemplate,
    UserEvalMetric,
)
from model_hub.models.experiments import (
    ExperimentAgentConfig,
    ExperimentComparison,
    ExperimentDatasetTable,
    ExperimentPromptConfig,
    ExperimentsTable,
)
from model_hub.models.run_prompt import PromptTemplate, PromptVersion
from model_hub.serializers.contracts import (
    MODEL_HUB_ERROR_RESPONSES,
    DatasetRowDiffRequestSerializer,
    ExperimentAdditionalEvaluationsRequestSerializer,
    ExperimentComparisonWeightsRequestSerializer,
    ExperimentRerunRequestSerializer,
    ExperimentTableRowsQuerySerializer,
    ModelHubErrorResponseSerializer,
    UserEvalMutationRequestSerializer,
)
from model_hub.serializers.experiment_contracts import (
    ExperimentAddEvalResponseSerializer,
    ExperimentCarryOverPreviewResponseSerializer,
    ExperimentComparisonDetailsResponseSerializer,
    ExperimentCreateV2ResponseSerializer,
    ExperimentDatasetComparisonResponseSerializer,
    ExperimentDerivedVariablesResponseSerializer,
    ExperimentEvaluationStatsResponseSerializer,
    ExperimentJsonSchemaResponseSerializer,
    ExperimentLegacyDetailResponseSerializer,
    ExperimentMessageResponseSerializer,
    ExperimentNameSuggestionResponseSerializer,
    ExperimentNameValidationResponseSerializer,
    ExperimentRerunStartResponseSerializer,
    ExperimentRowDiffResponseSerializer,
    ExperimentRunStartResponseSerializer,
    ExperimentStatsResponseSerializer,
    ExperimentStringResultResponseSerializer,
    ExperimentTableRowsResponseSerializer,
    ExperimentV2DetailResponseSerializer,
    ExperimentWorkflowResponseSerializer,
)
from model_hub.serializers.experiments import (
    ExperimentCarryOverPreviewSerializer,
    ExperimentCreateV2Serializer,
    ExperimentDetailV2Serializer,
    ExperimentListSerializer,
    ExperimentListV2Serializer,
    ExperimentRerunCellsSerializer,
    ExperimentsTableGetSerializer,
    ExperimentsTableSerializer,
    ExperimentsTableUpdateSerializer,
    ExperimentUpdateV2ResponseSerializer,
    ExperimentUpdateV2Serializer,
    HttpAppendRowsPreviewSerializer,
    with_full_results,
)
from model_hub.serializers.results_runs import ExperimentDetailV2QuerySerializer
from model_hub.services import eval_template_audit
from model_hub.services import experiment_target_admission as target_admission
from model_hub.services.bounded_dataset_read import (
    DATASET_ROW_ADJACENCY_MAX_ROWS,
    BoundedDatasetPageDepthExceeded,
    BoundedDatasetReadDeadline,
    BoundedDatasetReadDeadlineExceeded,
    BoundedDatasetReadLimitExceeded,
    assert_bounded_page,
    assert_bounded_projection,
    bounded_dataset_read,
)
from model_hub.services.composite_weights import (
    WEIGHTS_UNSET,
    edited_weight_overrides,
    entry_weight_overrides,
    metric_weight_overrides,
    with_weight_overrides,
)
from model_hub.services.dataset_snapshot import create_dataset_snapshot
from model_hub.services.dataset_table_snapshot import (
    DATASET_TABLE_EXACT_MAX_COLUMNS,
    DatasetTableExactLimitExceeded,
    assert_dataset_table_cells_within_limits,
    assert_dataset_table_response_within_limits,
)
from model_hub.services.eval_template_audit import audit_eval_template_change
from model_hub.services.eval_template_scope import scoped_eval_template
from model_hub.services.experiment_agent_versions import resolve_agent_version
from model_hub.services.experiment_list_filter import (
    PublicQueryError,
    filter_experiment_list,
)
from model_hub.services.experiment_submit import (
    Submission,
    ensure_one_trial,
    matching_submission,
    records_runs,
    stage_submission,
    submit_transaction,
)
from model_hub.services.experiment_waiting_rerun import (
    queue_waiting_rerun,
    rerun_waits,
    shown_status,
    shown_status_in,
    with_failed_recorded_runs,
)
from model_hub.services.external_metrics import (
    EXTERNAL_TEMPLATE_REFUSAL,
    ExternalMetricExecutionError,
    exclude_external,
    external_execution_refusal,
)
from model_hub.services.http_experiment_source import (
    REDACTED_CREDENTIAL,
    bind_http_submission,
    create_http_output_column,
    http_source_ids,
    is_credential_query_name,
    persist_http_source,
)
from model_hub.services.lifecycle import bulk_soft_delete
from model_hub.tasks.experiment_runner import process_experiments
from model_hub.utils.eval_list import (
    ERRORED_EVAL_COLUMN_STATUSES,
    get_errored_eval_cell_counts,
    grid_eval_column_status,
)
from model_hub.utils.eval_reasons import (
    eval_name_from_reason_column_name,
    is_reason_column_name,
)
from model_hub.utils.eval_result_columns import infer_eval_result_column_data_type
from model_hub.utils.eval_template_visibility import visible_eval_template_ids
from model_hub.utils.experiment_reference_scope import (
    voice_references_for,
)
from model_hub.utils.function_eval_params import (
    has_function_params_schema,
    normalize_eval_runtime_config,
)
from model_hub.utils.utils import get_diff
from model_hub.utils.workspace_scope import request_organization, request_workspace
from model_hub.views.experiment_runner import ExperimentRunner
from tfc.logging.credential_scrub import scrub_text
from tfc.middleware.workspace_context import get_current_workspace
from tfc.routers import primary_required
from tfc.utils.api_contracts import read_only_post, validated_request
from tfc.utils.base_viewset import BaseModelViewSetMixin, no_workspace_q
from tfc.utils.error_codes import get_error_message
from tfc.utils.functions import calculate_column_average
from tfc.utils.general_methods import GeneralMethods
from tfc.utils.pagination import ExtendedPageNumberPagination
from tfc.utils.tenant_scope import (
    caller_workspace,
    scope_to_caller,
    workspace_scope_q,
)

logger = structlog.get_logger(__name__)


try:
    from model_hub.services.experiment_eval_pins import (
        PIN_UNSET,
        _with_default_reason_column,
        binding_model,
        pinned_config,
        prepare_experiment_eval,
        resolve_eval_entries,
    )
except ImportError:
    PIN_UNSET = object()

    def _with_default_reason_column(config):
        cfg = dict(config or {})
        cfg.setdefault("reason_column", True)
        return cfg

    def binding_model(requested, template, pin):
        return requested or ModelChoices.TURING_LARGE.value

    def pinned_config(config, pin):
        return dict(config or {})

    def prepare_experiment_eval(entry, template, pin, *, config=None):
        return {
            "name": entry.get("name") or template.name,
            "template_id": template.id,
            "config": config if config is not None else (entry.get("config") or {}),
            "model": entry.get("model", ModelChoices.TURING_LARGE.value),
            "error_localizer": entry.get("error_localizer", False),
            "kb_id": entry.get("kb_id"),
            "composite_weight_overrides": entry.get("composite_weight_overrides"),
        }

    def resolve_eval_entries(
        entries, organization, *, accessible_templates=None, existing_metrics=None
    ):
        existing_metrics = existing_metrics or {}
        resolved = []
        qs = (
            accessible_templates
            if accessible_templates is not None
            else EvalTemplate.no_workspace_objects.filter(deleted=False)
        )
        for entry in entries:
            metric = existing_metrics.get(str(entry.get("id")))
            if metric is not None and str(metric.template_id) == str(
                entry.get("template_id")
            ):
                resolved.append((metric.template, metric.pinned_version))
                continue
            tid = entry.get("template_id")
            tmpl = qs.filter(id=tid).first()
            if tmpl is None:
                raise ValueError("Eval template not found")
            resolved.append((tmpl, PIN_UNSET))
        return resolved


def _choice_score_override(config):
    try:
        mod = _importlib.import_module("evaluations.engine.instance")
        fn = getattr(mod, "choice_score_override", None)
        if fn is not None:
            return fn(config)
    except ModuleNotFoundError:
        pass
    if not isinstance(config, dict):
        return None
    rc = config.get("run_config")
    if isinstance(rc, dict) and rc.get("choice_scores") is not None:
        return rc.get("choice_scores")
    return config.get("choice_scores")


def _validate_voice_prompt_references(entries, organization, workspace):
    from model_hub.services import voice_experiment_source

    for entry in entries or []:
        http = entry.get("http") or {}
        if http.get("protocol") == "voice":
            # The app greys Voice agent for the same reason (experiment_run_sources).
            if not voice_experiment_source.calls_are_placed():
                raise ValueError(voice_experiment_source.CALLS_NOT_PLACED)
            voice_references_for(
                organization,
                workspace,
                http.get("agent_definition_id"),
                http.get("scenario_id"),
            )


def get_rank_suffix(rank):
    """Return the appropriate suffix for the ranking number (1st, 2nd, 3rd, etc.)"""
    if 10 <= rank % 100 <= 20:
        return "th"
    return {1: "st", 2: "nd", 3: "rd"}.get(rank % 10, "th")


def normalize_score(value, min_val, max_val):
    """Normalize value to a 0-10 scale."""
    if min_val == max_val:
        return 5.0
    return normalize_val((min_val, max_val), (0, 10), value)


# Keys the credit-limit helper (`_mark_cells_usage_limit_error`) writes into
# `Cell.value_infos` that the frontend needs to render the upgrade CTA. The
# experiment serializer otherwise strips value_infos down to just `reason`,
# which loses the actionable metadata.
_USAGE_LIMIT_PASSTHROUGH_KEYS = (
    "error_code",
    "upgrade_cta",
    "dimension",
    "current_usage",
    "limit",
)

_DEFAULT_EXPERIMENT_COMPARISON_WEIGHTS = {
    "completion_tokens": 1,
    "total_tokens": 1,
    "response_time": 1,
}

#: A rerun or a configuration edit of an experiment created before
#: experiments kept a snapshot of their rows (snapshot_dataset is empty): its
#: prompts are only in its inline prompt_config, which no run reads, so it
#: would run nothing. It is refused before any write or workflow start. A
#: copy (Duplicate & edit) brings its inline prompts and runs them.
PRESNAPSHOT_RERUN_REFUSAL = (
    "This experiment was created before run snapshots and can't be re-run. "
    "Duplicate it to run it again."
)
#: The same refusal for one whose prompts are voice or image prompts: a copy
#: brings LLM prompts only, so it cannot be copied either. It still opens.
PRESNAPSHOT_NOT_DUPLICABLE = (
    "This experiment was created in an earlier version and can't be "
    "duplicated here. Create a new experiment."
)


def _presnapshot_refusal(experiments, requested_ids=None):
    """The refusal sentence for the first experiment from before snapshots
    among ``experiments`` (in ``requested_ids`` order when given), or None
    when every one has a snapshot."""
    from model_hub.services.inline_experiment_prompts import inline_experiment_type

    stale = {
        str(experiment.id): experiment
        for experiment in experiments
        if not experiment.snapshot_dataset_id
    }
    if not stale:
        return None
    order = [str(value) for value in requested_ids or []] + list(stale)
    first = next(stale[key] for key in order if key in stale)
    if inline_experiment_type(first) != "llm":
        return PRESNAPSHOT_NOT_DUPLICABLE
    return PRESNAPSHOT_RERUN_REFUSAL


def _start_saved_experiment(experiment, **selectors):
    """Start the run of a saved experiment that has no staged admission.

    Returns the workflow id, or None when it did not start: the experiment is
    saved by now, keeps its status, and can be run again.
    """
    from tfc.temporal.experiments import start_experiment_v2_workflow

    try:
        started_id = start_experiment_v2_workflow(
            experiment_id=str(experiment.id), **selectors
        )
    except Exception as wf_err:  # noqa: BLE001 - nothing is left to undo
        logger.warning(
            "Failed to start V2 Temporal workflow for experiment",
            experiment_id=str(experiment.id),
            error=str(wf_err),
        )
        return None
    return started_id if isinstance(started_id, str) and started_id else None


@contextlib.contextmanager
def results_kept_unless_started(experiment):
    """Empty result cells and start their rerun as one unit.

    A start that fails gives the cells their results back. The experiment's
    status is saved before, on its own: the worker can be faster than the commit,
    and it sends nothing for an experiment that it still reads as stopped.
    """
    status_before = experiment.status
    experiment.status = StatusType.RUNNING.value
    experiment.save(update_fields=["status"])
    try:
        with transaction.atomic():
            yield
    except Exception:
        ExperimentsTable.objects.filter(
            id=experiment.id, status=StatusType.RUNNING.value
        ).update(status=status_before)
        raise


def _start_cells_rerun(experiment, **selectors):
    """Start a rerun that writes the result cells and no recorded run."""
    from model_hub.services.experiment_submit import mark_results_in_cells
    from tfc.temporal.experiments import start_rerun_cells_v2_workflow

    mark_results_in_cells(experiment.pk)
    return start_rerun_cells_v2_workflow(experiment_id=str(experiment.id), **selectors)


def _copied_prompt(request, organization, entry):
    """Save the inline prompt a copy's entry names (copy_of: an experiment
    from before snapshots and one of its prompts) for the entry's model, with
    the shared builder (services/inline_experiment_prompts.py). Returns
    ((prompt_id, prompt_version_id), None), or (None, (status, sentence))
    when it cannot. The entry is left as it was sent, so the create, its
    retry and an Idempotency-Key replay hash the same body. Runs inside the
    create's one transaction, so a create refused later keeps no prompt."""
    from model_hub.services.inline_experiment_prompts import (
        InlinePromptNotFound,
        saved_prompt_for,
    )

    copy_of = entry["copy_of"]
    source = (
        _scoped_experiment_queryset(request, organization)
        .select_related("dataset")
        .filter(id=copy_of["experiment_id"])
        .first()
    )
    if source is None:
        return None, (404, "Experiment not found")
    try:
        template, version = saved_prompt_for(
            source, copy_of["prompt_index"], entry.get("model")
        )
    except InlinePromptNotFound as error:
        return None, (400, str(error))
    return (template.id, version.id), None


def _request_workspace_filter(request, field_name="dataset__workspace"):
    workspace = getattr(request, "workspace", None) or get_current_workspace()
    if not workspace:
        # Every workspace for an organization Admin or Owner, else none.
        return no_workspace_q(request)
    if getattr(workspace, "is_default", False):
        return (
            Q(**{field_name: workspace})
            | Q(
                **{
                    f"{field_name}__is_default": True,
                    f"{field_name}__organization": workspace.organization,
                }
            )
            | Q(**{f"{field_name}__isnull": True})
        )
    return Q(**{field_name: workspace})


_ORG_UNSET = object()


def _request_organization(request):
    organization = request_organization(request)
    if organization is not None:
        return organization
    if getattr(request, "organization", _ORG_UNSET) is not _ORG_UNSET:
        return None
    raw_req = getattr(request, "_request", request)
    for target in (request, raw_req):
        scope = getattr(target, "_authenticated_request_scope", _ORG_UNSET)
        if scope is not _ORG_UNSET:
            return None
    force_user = getattr(raw_req, "_force_auth_user", None)
    if force_user is not None and getattr(force_user, "is_authenticated", False):
        from accounts.authentication import APIKeyAuthentication

        return APIKeyAuthentication()._resolve_organization(request, force_user)
    return None


def _scoped_experiment_queryset(request, organization=None, *, listed_only=False):
    """The caller's experiments. ``listed_only`` is for list reads: it drops the
    hidden one-row hosts of quick tests, which detail reads must still find."""
    organization = organization or _request_organization(request)
    if organization is None:
        return ExperimentsTable.objects.none()
    queryset = ExperimentsTable.objects.filter(
        _request_workspace_filter(request),
        dataset__in=_scoped_dataset_queryset(request, organization),
        dataset__organization=organization,
        deleted=False,
    )
    if listed_only:
        from model_hub.services.dataset_quick_tests import without_quick_tests

        queryset = without_quick_tests(queryset)
    return queryset


def _filtered_experiment_list(request, queryset):
    """The list queryset narrowed by the strict ``filter=`` expression, if any."""
    try:
        return filter_experiment_list(queryset, request.query_params.get("filter"))
    except PublicQueryError as exc:
        raise ValidationError({"filter": [exc.message]}) from exc


def _scoped_prompt_template_queryset(organization, *, request=None, workspace=None):
    from model_hub.utils.workspace_scope import workspace_filter

    qs = PromptTemplate.objects.filter(
        organization=organization,
        deleted=False,
    )
    if request is not None:
        return qs.filter(_request_workspace_filter(request, "workspace"))
    if workspace is not None:
        return qs.filter(workspace_filter(workspace, field_name="workspace"))
    return qs


def _scoped_prompt_version_queryset(organization, *, request=None, workspace=None):
    from model_hub.utils.workspace_scope import workspace_filter

    qs = PromptVersion.objects.select_related("original_template").filter(
        original_template__organization=organization,
        original_template__deleted=False,
        deleted=False,
    )
    if request is not None:
        return qs.filter(
            _request_workspace_filter(request, "original_template__workspace")
        )
    if workspace is not None:
        return qs.filter(
            workspace_filter(workspace, field_name="original_template__workspace")
        )
    return qs


def _scoped_dataset_queryset(request, organization=None):
    organization = organization or _request_organization(request)
    if organization is None:
        return Dataset.objects.none()
    from model_hub.services.dataset_permissions import visible_datasets

    return visible_datasets(
        request,
        Dataset.objects.filter(
            _request_workspace_filter(request, "workspace"),
            organization=organization,
            deleted=False,
        ),
    )


def _lock_http_experiment(request, experiment_id, organization):
    """Lock source dataset, then experiment; keep scope joins out of lock queries."""
    scoped = _scoped_experiment_queryset(request, organization)
    dataset_id = scoped.values_list("dataset_id", flat=True).get(pk=experiment_id)
    # Default-workspace compatibility includes a nullable workspace join. Keep
    # that authorization predicate in an unlocked subquery. Do not use exists():
    # its SELECT 1 drops the selected model fields needed for FOR UPDATE OF self.
    dataset = Dataset.no_workspace_objects.select_for_update(of=("self",)).get(
        pk=dataset_id,
        pk__in=_scoped_dataset_queryset(request, organization).values("pk"),
    )
    return ExperimentsTable.no_workspace_objects.select_for_update(of=("self",)).get(
        pk=experiment_id,
        dataset_id=dataset.pk,
        pk__in=scoped.values("pk"),
    )


def _scoped_eval_metric_queryset(request, dataset, organization=None):
    """Dataset metrics the request may attach to an experiment for execution.

    External metrics (SRV-5) are scored by the caller and never executed, so
    they are never part of this set; ``_validate_legacy_experiment_payload``
    refuses them by name before it uses this queryset.
    """
    organization = organization or _request_organization(request)
    if organization is None:
        return UserEvalMetric.objects.none()
    return exclude_external(
        UserEvalMetric.objects.filter(
            _request_workspace_filter(request, "workspace"),
            organization=organization,
            dataset=dataset,
            deleted=False,
        )
    )


def _scoped_graph_versions(request):
    """Graph versions whose graph is in the request's organization and workspace."""
    from agent_playground.models.graph_version import GraphVersion

    return scope_to_caller(
        GraphVersion.no_workspace_objects.select_related("graph"),
        request,
        organization_field="graph__organization",
        workspace_field="graph__workspace",
    )


def _scoped_prompt_versions(request):
    """Prompt versions whose template is in the request's organization and
    workspace (including legacy workspace-less templates in the same org)."""
    from tfc.utils.tenant_scope import workspace_scope_q

    organization = _request_organization(request)
    if organization is None:
        return PromptVersion.objects.none()
    workspace = request_workspace(request)
    qs = PromptVersion.objects.select_related("original_template").filter(
        original_template__organization=organization,
        original_template__deleted=False,
        deleted=False,
    )
    if workspace is not None:
        qs = qs.filter(workspace_scope_q(workspace, "original_template__workspace"))
    return qs


def _accessible_eval_templates(organization, workspace):
    """Eval templates usable from ``organization`` and ``workspace``: system
    templates, and the organization's user templates in ``workspace`` or in no
    workspace."""
    from model_hub.services.eval_group import filter_eval_templates_for_group_scope

    return filter_eval_templates_for_group_scope(
        EvalTemplate.no_workspace_objects.all(), organization, workspace
    )


def _scoped_eval_template(organization, template_id, *, request=None):
    """Return the eval template if it is built-in or readable by the caller."""
    if request is not None:
        return EvalTemplate.no_workspace_objects.filter(
            _readable_eval_template_filter(request, organization, field_prefix=""),
            id=template_id,
        ).first()
    return scoped_eval_template(organization, template_id)


def _usable_external_template(organization, workspace, template_id):
    """Whether ``template_id`` names an external (SRV-5) template usable from
    ``organization`` and ``workspace``: the scope of
    ``_accessible_eval_templates`` before it drops external templates. Another
    organization's or workspace's external template is not usable, so its id
    is answered like an id that does not exist."""
    from model_hub.services.eval_group import _accessible_eval_template_filter

    return EvalTemplate.no_workspace_objects.filter(
        _accessible_eval_template_filter(organization, workspace),
        id=template_id,
        eval_type=EXTERNAL_EVAL_TYPE,
    ).exists()


def _require_knowledge_base(kb_id, organization, workspace):
    """Raise ValueError unless ``kb_id`` names a knowledge base file of
    ``organization`` in ``workspace``. No ``kb_id`` passes."""
    if not kb_id:
        return
    if not KnowledgeBaseFile.no_workspace_objects.filter(
        workspace_scope_q(workspace), id=kb_id, organization=organization
    ).exists():
        raise ValueError("Knowledge base not found.")


class _EvalTemplateOutOfScope(ValueError):
    """Raised when an eval template is missing or outside the caller scope."""


def _require_eval_metric_entries(
    eval_entries, organization, workspace, *, existing_metrics=None
):
    """Validate template/KB scope before resolving pins and before any write.

    New/changed templates require current organization/workspace access. A
    stored unchanged template is kept only if its pin is also unchanged (the
    subsequent resolver checks that). New/changed KBs require workspace scope;
    unchanged KBs still require organization ownership on every write.
    """
    existing_metrics = existing_metrics or {}
    accessible_templates = _accessible_eval_templates(organization, workspace)
    for entry in eval_entries:
        metric = existing_metrics.get(str(entry.get("id")))
        same_template = metric is not None and str(metric.template_id) == str(
            entry["template_id"]
        )
        if (
            not same_template
            and not accessible_templates.filter(id=entry["template_id"]).exists()
        ):
            raise _EvalTemplateOutOfScope("Eval template not found.")
        kb_id = entry.get("kb_id")
        if metric is None or str(metric.kb_id or "") != str(kb_id or ""):
            _require_knowledge_base(kb_id, organization, workspace)


def _resolve_experiment_eval_entries(
    eval_entries, organization, workspace, *, existing_metrics=None
):
    """Validate all references, then pins, then Choices score overrides and
    composite child weights, before any create/update writes."""
    _require_eval_metric_entries(
        eval_entries, organization, workspace, existing_metrics=existing_metrics
    )
    resolved = resolve_eval_entries(
        eval_entries,
        organization,
        accessible_templates=_accessible_eval_templates(organization, workspace),
        existing_metrics=existing_metrics,
    )
    from model_hub.utils.composite_weight_checks import check_binding_weights
    from model_hub.utils.scoring import validate_choice_score_override

    stored = existing_metrics or {}
    for entry, (template, pin) in zip(eval_entries, resolved, strict=True):
        validate_choice_score_override(template, entry.get("config"))
        check_binding_weights(
            entry,
            template,
            version=None if pin is PIN_UNSET else pin,
            metric=stored.get(str(entry.get("id"))),
        )
    return resolved


def _readable_eval_template_filter(
    request, organization=None, field_prefix="template__"
):
    """Scope related eval templates to built-in or caller-readable org/workspace rows."""
    built_in_filter = Q(
        **{
            f"{field_prefix}owner": OwnerChoices.SYSTEM.value,
            f"{field_prefix}organization__isnull": True,
            f"{field_prefix}workspace__isnull": True,
        }
    )
    organization = organization or _request_organization(request)
    if organization is None:
        return built_in_filter
    return built_in_filter | (
        Q(**{f"{field_prefix}organization": organization})
        & _request_workspace_filter(request, f"{field_prefix}workspace")
    )


def _bounded_experiment_read_error(*, status_code, code, detail):
    return Response(
        {"status": False, "code": code, "detail": detail},
        status=status_code,
    )


def _validate_legacy_experiment_payload(request, validated_data, *, experiment=None):
    dataset = validated_data.get("dataset") or (
        experiment.dataset if experiment else None
    )
    if not dataset:
        return None, None, [], "Dataset not found"

    scoped_dataset = _scoped_dataset_queryset(request).filter(id=dataset.id).first()
    if not scoped_dataset:
        return None, None, [], "Dataset not found"

    column = validated_data.get("column") or (experiment.column if experiment else None)
    scoped_column = None
    if column:
        scoped_column = Column.objects.filter(
            id=column.id,
            dataset=scoped_dataset,
            deleted=False,
        ).first()
        if not scoped_column:
            return scoped_dataset, None, [], "Column not found in dataset"

    metrics = list(validated_data.get("user_eval_template_ids") or [])
    if metrics:
        metric_ids = [metric.id for metric in metrics]
        # Checked against the scoped dataset so the message only names
        # metrics the caller can see; the callers turn this into a 400.
        refusal = external_execution_refusal(
            metric_ids,
            queryset=UserEvalMetric.objects.filter(
                dataset=scoped_dataset, deleted=False
            ),
        )
        if refusal:
            raise ExternalMetricExecutionError(refusal)
        scoped_metrics = list(
            _scoped_eval_metric_queryset(request, scoped_dataset)
            .filter(id__in=metric_ids)
            .distinct()
        )
        if len(scoped_metrics) != len(set(metric_ids)):
            return (
                scoped_dataset,
                scoped_column,
                [],
                "Evaluation metric not found in dataset",
            )
        metrics_by_id = {metric.id: metric for metric in scoped_metrics}
        metrics = [metrics_by_id[metric_id] for metric_id in metric_ids]

    return scoped_dataset, scoped_column, metrics, None


def _normalize_experiment_comparison_weights(weights):
    normalized = dict(weights or {})
    for key, default_value in _DEFAULT_EXPERIMENT_COMPARISON_WEIGHTS.items():
        try:
            normalized[key] = float(normalized.get(key, default_value))
        except (TypeError, ValueError):
            normalized[key] = default_value
    return normalized


def _passthrough_usage_limit_fields(cell_data, value_infos):
    """Copy credit-limit fields from raw `value_infos` into the serialized cell.

    The experiment endpoint deliberately strips `value_infos` to keep payloads
    small, but credit-limit cells need a few extra fields so the frontend can
    render "Upgrade plan" CTAs. Mutates `cell_data["value_infos"]` in place.
    """
    if not isinstance(value_infos, dict):
        return
    target = cell_data.setdefault("value_infos", {})
    for key in _USAGE_LIMIT_PASSTHROUGH_KEYS:
        if value_infos.get(key) is not None and key not in target:
            target[key] = value_infos[key]
    if value_infos.get("previous_scores") and "previous_scores" not in target:
        target["previous_scores"] = value_infos["previous_scores"]


def extract_cell_usage(cell):
    """Extract usage metrics from a cell's value_infos.

    Returns a dict with prompt_tokens, completion_tokens, total_tokens,
    response_time or None if parsing fails.
    """
    try:
        value_infos = json.loads(cell.value_infos) if cell.value_infos else {}
        metadata = (
            value_infos.get("metadata", {})
            if isinstance(value_infos.get("metadata"), dict)
            else json.loads(value_infos.get("metadata", "{}"))
        )
        usage = metadata.get("usage", {})
        if not usage:
            return None
        return {
            "prompt_tokens": usage.get("prompt_tokens") or 0,
            "completion_tokens": usage.get("completion_tokens") or 0,
            "total_tokens": usage.get("total_tokens") or 0,
            "response_time": metadata.get("response_time"),
        }
    except (json.JSONDecodeError, AttributeError, TypeError):
        return None


def parse_model_spec(model_spec):
    """Parse a model spec (string or dict) into (name, display_name, config)."""
    if isinstance(model_spec, dict):
        return (
            model_spec.get("name", ""),
            model_spec.get("display_name"),
            model_spec.get("config") or {},
        )
    return str(model_spec), None, {}


def _can_persist_experiment_comparison(request, experiment) -> bool:
    """Return True only when caller holds write/edit rights to persist rankings.

    Prevents read-only viewers (DSX P0-5) from mutating shared
    ``ExperimentComparison`` rows through read-only comparison POST endpoints.
    """
    workspace = getattr(request, "workspace", None)
    user = getattr(request, "user", None)
    if (
        workspace is not None
        and user is not None
        and hasattr(user, "can_write_to_workspace")
        and not user.can_write_to_workspace(workspace)
    ):
        from accounts.models.organization_membership import OrganizationMembership

        legacy_org_user = (
            getattr(user, "organization_id", None) == workspace.organization_id
            and not OrganizationMembership.no_workspace_objects.filter(
                organization=workspace.organization,
                deleted=False,
                is_active=True,
            ).exists()
        )
        if not legacy_org_user:
            return False
    dataset = getattr(experiment, "dataset", None)
    if dataset is not None and getattr(dataset, "pk", None) is not None:
        try:
            from model_hub.services import dataset_share as _dataset_sharing

            access = _dataset_sharing.access_view(request, dataset)
            return bool(access["me"]["perms"].get("edit"))
        except Exception:  # noqa: BLE001
            # Fail closed on ACL lookup errors for real dataset records.
            return False
    return True


def rank_and_persist_comparisons(
    experiment_id, dataset_metrics, weights, *, persist: bool = True
):
    """Normalize scores, optionally persist comparisons, sort and assign ranks.

    Mutates dataset_metrics in place (adds normalized_scores, overall_rating,
    rank, rank_suffix, total_datasets). Persists to ExperimentComparison only
    when ``persist=True``.
    """
    weights = _normalize_experiment_comparison_weights(weights)

    def cost_range(key):
        # 0 says that nothing was measured: the reference column runs no model,
        # and a variant may have no call that succeeded.
        measured = [d[key] for d in dataset_metrics if d[key]]
        return {"min": min(measured, default=0), "max": max(measured, default=0)}

    # Calculate metrics range
    metrics_range = {
        "completion_tokens": cost_range("avg_completion_tokens"),
        "total_tokens": cost_range("avg_total_tokens"),
        "response_time": cost_range("avg_response_time"),
        "score": {
            "min": min(
                (d["avg_score"] for d in dataset_metrics if d["avg_score"] is not None),
                default=0,
            ),
            "max": max(
                (d["avg_score"] for d in dataset_metrics if d["avg_score"] is not None),
                default=10,
            ),
        },
    }

    for metrics in dataset_metrics:
        ct = metrics["avg_completion_tokens"] or 0
        tt = metrics["avg_total_tokens"] or 0
        rt = metrics["avg_response_time"] or 0

        # Latency and token consumption are costs: lower is better. Normalize
        # first; scaling both a value and its range would cancel its weight.
        # Next to measured costs, one that was not measured earns no points.
        normalized_scores = {
            key: (
                10
                - normalize_score(
                    value, metrics_range[key]["min"], metrics_range[key]["max"]
                )
                if value or not metrics_range[key]["max"]
                else 0.0
            )
            for key, value in (
                ("completion_tokens", ct),
                ("total_tokens", tt),
                ("response_time", rt),
            )
        }

        if metrics["avg_score"] is not None:
            normalized_scores["score"] = normalize_score(
                metrics["avg_score"],
                metrics_range["score"]["min"],
                metrics_range["score"]["max"],
            )

        metrics["normalized_scores"] = normalized_scores
        # Evaluation-specific importance is already folded into avg_score.
        # Zero-weight operational metrics do not contribute to the denominator.
        active_weights = {
            key: (1 if key == "score" else weights[key])
            for key in normalized_scores
            if key == "score" or weights[key] > 0
        }
        total_weight = sum(active_weights.values())
        metrics["overall_rating"] = (
            sum(
                normalized_scores[key] * weight
                for key, weight in active_weights.items()
            )
            / total_weight
            if total_weight
            else 0
        )

        if persist:
            update_id = (
                metrics["dataset_id"]
                if ExperimentDatasetTable.objects.filter(
                    id=metrics["dataset_id"]
                ).exists()
                else None
            )
            ExperimentComparison.objects.update_or_create(
                experiment_id=experiment_id,
                experiment_dataset_id=update_id,
                response_time_weight=weights["response_time"],
                scores_weight=dict(weights.items()),
                total_tokens_weight=weights["total_tokens"],
                completion_tokens_weight=weights["completion_tokens"],
                defaults={
                    "avg_completion_tokens": metrics["avg_completion_tokens"],
                    "avg_total_tokens": metrics["avg_total_tokens"],
                    "avg_response_time": metrics["avg_response_time"],
                    "avg_score": metrics["avg_score"],
                    "normalized_completion_tokens": metrics["normalized_scores"][
                        "completion_tokens"
                    ],
                    "normalized_total_tokens": metrics["normalized_scores"][
                        "total_tokens"
                    ],
                    "normalized_response_time": metrics["normalized_scores"][
                        "response_time"
                    ],
                    "normalized_score": metrics["normalized_scores"].get("score"),
                    "overall_rating": metrics["overall_rating"],
                },
            )

    # Sort and rank
    dataset_metrics.sort(key=lambda x: x["overall_rating"], reverse=True)
    for rank, metrics in enumerate(dataset_metrics, 1):
        metrics["rank"] = rank
        metrics["rank_suffix"] = get_rank_suffix(rank)
        metrics["total_datasets"] = len(dataset_metrics)

        if persist:
            update_id = (
                metrics["dataset_id"]
                if ExperimentDatasetTable.objects.filter(
                    id=metrics["dataset_id"]
                ).exists()
                else None
            )
            ExperimentComparison.objects.filter(
                experiment_id=experiment_id,
                experiment_dataset_id=update_id,
                deleted=False,
            ).update(rank=rank)


# A credential written inside a text: ``--api-key x``, ``TOKEN=x`` or ``"token": "x"``.
_CREDENTIAL_IN_TEXT = re.compile(
    r"""(?<![\w-])(?P<before>(?P<name>-{0,2}\w[\w-]*)(?:=|"\s*:\s*(?="))|(?P<flag>--?\w[\w-]*)[ \t]+)"""
    r"""(?P<quote>["']?)(?P<value>(?!-|\$|\{\{)(?:(?<=")[^"]+|(?<=')[^']+|[^\s&"']+))"""
)


def _without_credentials_in(text):
    """``$NAME`` and ``{{variable}}`` are references, so they stay."""

    def hide(match):
        if not is_credential_query_name(match["name"] or match["flag"]):
            return match[0]
        return match["before"] + match["quote"] + REDACTED_CREDENTIAL

    return scrub_text(_CREDENTIAL_IN_TEXT.sub(hide, text))


# Keys of a harness recipe that name a credential or its kind, not its value.
_HARNESS_REFERENCES = frozenset(
    {"name", "kind", "type", "scheme", "header", "secret", "secret_ref", "env_secret"}
)


def _without_literal_credentials(value, credential=False):
    """A harness recipe as reads show it, like an HTTP source: names stay, values go.

    MCP servers, sandbox and secrets are free-form JSON, so a credential is known
    by its key, by the name beside it ({name, value}), by the flag before it in a
    list of arguments, or by its shape.
    """
    if isinstance(value, dict):
        beside = value.get("name") or value.get("key") or value.get("header") or ""
        return {
            key: _without_literal_credentials(
                item,
                not (key in _HARNESS_REFERENCES and isinstance(item, str))
                and (
                    credential
                    or is_credential_query_name(str(key))
                    or is_credential_header(key)
                    or (key == "value" and is_credential_query_name(str(beside)))
                ),
            )
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [
            _without_literal_credentials(
                item,
                credential
                or (
                    isinstance(before, str)
                    and before.startswith("-")
                    and "=" not in before
                    and is_credential_query_name(before)
                ),
            )
            for before, item in zip([None, *value], value, strict=False)
        ]
    if credential and value not in (None, "") and not isinstance(value, bool):
        return REDACTED_CREDENTIAL
    return _without_credentials_in(value) if isinstance(value, str) else value


def _mapping_without_credentials(mapping):
    """Text constants of a credential-named variable go; column references stay."""
    shown = {}
    for name, binding in (mapping or {}).items():
        credential = is_credential_query_name(str(name))
        if isinstance(binding, dict) and binding.get("kind") == "constant":
            binding = {
                **binding,
                "value": _without_literal_credentials(
                    binding.get("value", ""), credential
                ),
            }
        elif isinstance(binding, str) and not _names_a_column(binding):
            binding = _without_literal_credentials(binding, credential)
        shown[name] = binding
    return shown


def _names_a_column(binding):
    try:
        uuid.UUID(binding.partition("::")[0])
    except ValueError:
        return False
    return True


def _harness_without_credentials(source):
    config = source["harness_config"]
    return {
        **source,
        "harness_config": {
            **_without_literal_credentials(config),
            # A long text for the harness to read, shown as it was written.
            **{key: config[key] for key in ("instructions",) if key in config},
        },
        "variable_mapping": _mapping_without_credentials(source["variable_mapping"]),
    }


def _answer_without_credentials(request, response):
    """For the edits in other modules, which answer with the plain serializer."""
    if not getattr(request, "mcp_response", False):
        return response
    result = response.data.get("result") if response.status_code == 200 else None
    if isinstance(result, dict) and result.get("harness_configs"):
        result["harness_configs"] = [
            _harness_without_credentials(source) for source in result["harness_configs"]
        ]
    return response


class _ExperimentDetailSerializer(ExperimentDetailV2Serializer):
    """The detail every answer here returns: an agent reads no literal credential."""

    def _for_agent(self):
        """The web app and REST callers send these settings back, so they get them whole."""
        return getattr(self.context.get("request"), "mcp_response", False)

    def get_harness_configs(self, obj):
        sources = super().get_harness_configs(obj)
        if not self._for_agent():
            return sources
        return [_harness_without_credentials(source) for source in sources]

    def get_prompt_configs(self, obj):
        prompts = super().get_prompt_configs(obj)
        if self._for_agent():
            for prompt in prompts:
                for key in ("model_config", "model_params", "configuration"):
                    prompt[key] = _without_literal_credentials(prompt.get(key))
        return prompts

    def get_inline_prompt_configs(self, obj):
        prompts = super().get_inline_prompt_configs(obj)
        if self._for_agent():
            for prompt in prompts:
                for key in ("model_params", "configuration"):
                    if prompt.get(key):
                        prompt[key] = _without_literal_credentials(prompt[key])
        return prompts

    def get_user_eval_metrics(self, obj):
        evaluators = super().get_user_eval_metrics(obj)
        if self._for_agent():
            for evaluator in evaluators:
                settings = evaluator["config"]
                if isinstance(settings, dict) and settings.get("config"):
                    evaluator["config"] = {
                        **settings,
                        "config": _without_literal_credentials(settings["config"]),
                    }
        return evaluators

    def get_http_configs(self, obj):
        sources = super().get_http_configs(obj)
        if not self._for_agent():
            return sources
        for source in sources:
            http = source["http"]
            source["variable_mapping"] = _mapping_without_credentials(
                source.get("variable_mapping")
            )
            for header in http.get("headers") or []:
                if header.get("value"):
                    header["value"] = _without_credentials_in(header["value"])
            if http.get("body_template"):
                http["body_template"] = _without_credentials_in(http["body_template"])
            if http.get("mcp_tool"):
                tool = http["mcp_tool"]
                http["mcp_tool"] = {
                    **tool,
                    "arguments": _mapping_without_credentials(tool.get("arguments")),
                }
        return sources


class DateTimeFilter(django_filters.Filter):
    def filter(self, qs, value):
        if not value:
            return qs

        try:
            params = self.parent.request.query_params
            filter_op = params.get("filter_op", "equals")

            if filter_op == "between" or filter_op == "not_between":
                # Expect value to be a comma-separated string of two dates
                date_strings = value.split(",")
                if len(date_strings) != 2:
                    raise ValueError("Between operation requires two dates")
                dates = [
                    datetime.strptime(ds.strip(), "%Y-%m-%d %H:%M:%S")
                    for ds in date_strings
                ]

                if filter_op == "between":
                    return qs.filter(created_at__range=dates)
                else:  # not_between
                    return qs.exclude(created_at__range=dates)

            # Convert single date string to datetime
            filter_value = datetime.strptime(value, "%Y-%m-%d %H:%M:%S")

            filter_map = {
                "equals": "created_at",
                "not_equals": "created_at",
                "greater_than": "created_at__gt",
                "less_than": "created_at__lt",
                "greater_than_or_equal": "created_at__gte",
                "less_than_or_equal": "created_at__lte",
            }

            if filter_op not in filter_map:
                raise ValueError(f"Invalid filter operation: {filter_op}")

            filter_lookup = filter_map[filter_op]

            if filter_op == "not_equals":
                return qs.exclude(created_at=filter_value)

            return qs.filter(**{filter_lookup: filter_value})

        except ValueError as e:
            raise ValidationError(
                {
                    "created_at": [
                        f"Invalid datetime format. Must be in the format: YYYY-MM-DD HH:MM:SS. Error: {str(e)}"
                    ]
                }
            ) from e


class ExperimentFilter(django_filters.FilterSet):
    created_at = DateTimeFilter()
    status = django_filters.ChoiceFilter(
        choices=StatusType.get_choices(), method="filter_status"
    )
    dataset_id = django_filters.UUIDFilter(field_name="dataset_id")

    class Meta:
        model = ExperimentsTable
        fields = ["created_at", "status", "dataset_id"]

    def filter_status(self, queryset, name, value):
        # By the status the list answers.
        return queryset.filter(shown_status_in([value]))


class ExperimentsTableView(APIView):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    @swagger_auto_schema(
        responses={
            200: ExperimentLegacyDetailResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        }
    )
    def get(self, request):
        experiment_id = request.query_params.get("experiment_id")
        organization = _request_organization(request)
        try:
            experiment = (
                _scoped_experiment_queryset(request, organization)
                .select_related("dataset")
                .get(id=experiment_id)
            )
            serializer = ExperimentsTableSerializer(experiment).data
            return self._gm.success_response(serializer)
        except ExperimentsTable.DoesNotExist:
            return self._gm.not_found("Experiment not found")
        except Exception:
            return self._gm.bad_request("Invalid experiment ID")

    @validated_request(
        request_serializer=ExperimentsTableSerializer,
        responses={
            200: ExperimentRunStartResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
        serializer_context=lambda request: {"request": request},
    )
    def post(self, request):
        try:
            validated_data = request.validated_data
            dataset, column, eval_metrics, validation_error = (
                _validate_legacy_experiment_payload(request, validated_data)
            )
            if validation_error:
                return self._gm.not_found(validation_error)

            if experiment_name_exists(validated_data["name"], dataset):
                return self._gm.bad_request(get_error_message("EXPERIMENT_NAME_EXISTS"))

            experiment = ExperimentsTable.objects.create(
                name=validated_data["name"],
                dataset=dataset,
                column=column,
                prompt_config=validated_data["prompt_config"],
                user=request.user,
            )
            if "user_eval_template_ids" in validated_data:
                experiment.user_eval_template_ids.set(eval_metrics)

            # Start Temporal workflow immediately (don't wait for periodic task)
            workflow_id: str | None = None
            try:
                from tfc.temporal.experiments import start_experiment_workflow

                started_id = start_experiment_workflow(
                    experiment_id=str(experiment.id),
                    max_concurrent_rows=10,
                )
                if isinstance(started_id, str) and started_id:
                    workflow_id = started_id
                logger.info(
                    "Started Temporal workflow %s for new experiment %s",
                    started_id,
                    experiment.id,
                )
            except Exception as e:
                logger.warning(
                    f"Failed to start Temporal workflow for experiment {experiment.id}: {e}. "
                    "Will be picked up by periodic task."
                )

            return self._gm.success_response(
                {
                    "experiment_id": str(experiment.id),
                    "run_id": workflow_id or str(experiment.id),
                    "status": experiment.status,
                    "message": f"Experiment created successfully. experiment_id={experiment.id}",
                }
            )
        except ExternalMetricExecutionError as e:
            return self._gm.bad_request(str(e))
        except Exception as e:
            logger.exception(f"Error in creating experiment: {str(e)}")
            return self._gm.bad_request(get_error_message("FAILED_TO_CREATE_EXP"))

    @validated_request(
        request_serializer=ExperimentsTableUpdateSerializer,
        responses={
            200: ExperimentStringResultResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
        serializer_context=lambda request: {"request": request},
    )
    def put(self, request):
        try:
            validated_data = request.validated_data
            pk = str(validated_data["experiment_id"])
            re_run = validated_data.get("re_run", False)
            experiment = (
                _scoped_experiment_queryset(request)
                .select_related("dataset", "column")
                .filter(pk=pk)
                .first()
            )
            if not experiment:
                return self._gm.not_found("Experiment not found")

            dataset, column, eval_metrics, validation_error = (
                _validate_legacy_experiment_payload(
                    request, validated_data, experiment=experiment
                )
            )
            if validation_error:
                return self._gm.not_found(validation_error)

            if experiment_name_exists(validated_data["name"], dataset, exclude_id=pk):
                return self._gm.bad_request(get_error_message("EXPERIMENT_NAME_EXISTS"))

            ExperimentsTable.objects.filter(id=pk).update(
                name=validated_data.get("name", experiment.name),
                dataset=dataset,
                column=column,
                prompt_config=validated_data.get(
                    "prompt_config", experiment.prompt_config
                ),
            )
            if "user_eval_template_ids" in validated_data:
                experiment.user_eval_template_ids.set(eval_metrics)

            if re_run:
                try:
                    from tfc.temporal.experiments import start_experiment_workflow

                    experiment_dataset_table = experiment.experiments_datasets

                    if experiment_dataset_table.exists():
                        bulk_soft_delete(experiment_dataset_table)

                    workflow_id = start_experiment_workflow(
                        experiment_id=str(experiment.id),
                        max_concurrent_rows=10,
                    )
                    logger.info(
                        f"Started Temporal workflow {workflow_id} for new experiment {experiment.id}"
                    )
                except Exception as e:
                    logger.warning(
                        f"Failed to start Temporal workflow for experiment {experiment.id}: {e}. "
                        "Will be picked up by periodic task."
                    )

            return self._gm.success_response("Experiment updated successfully.")
        except ExternalMetricExecutionError as e:
            return self._gm.bad_request(str(e))
        except Exception as e:
            logger.exception(f"Error in updating experiment: {str(e)}")
            return self._gm.bad_request(get_error_message("FAILED_TO_UPDATE_EXP"))


class ExperimentsTableDetailView(BaseModelViewSetMixin, generics.ListAPIView):
    queryset = ExperimentsTable.objects.all()
    serializer_class = ExperimentsTableGetSerializer
    filter_backends = [SearchFilter]
    search_fields = ["name"]
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        dataset_id = self.request.query_params.get("dataset_id")

        experiments = _scoped_experiment_queryset(self.request, listed_only=True)

        if dataset_id:
            experiments = experiments.filter(dataset_id=dataset_id)
        return experiments


class DatasetExperimentsView(APIView):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]
    # Mounted with and without {row_id}; the row route reads one row.
    swagger_route_operation_ids = {
        (
            "get",
            "/model-hub/experiments/{experiment_id}/{row_id}/",
        ): "model-hub_experiments_row_read",
    }

    def _get_base_cell_data(
        self, cell, base_column, group_id, experiment, prefetched_base_cells=None
    ):
        """Extract base cell data for comparison if needed."""
        if not experiment.column:
            return None, {}
        # Skip diff for the base column itself
        if str(cell.column_id) == str(experiment.column_id):
            return None, {}
        # Skip diff for evaluation columns
        if cell.column.source in (
            SourceChoices.EXPERIMENT_EVALUATION.value,
            SourceChoices.EVALUATION.value,
            SourceChoices.EVALUATION_REASON.value,
            SourceChoices.EXPERIMENT_EVALUATION_TAGS.value,
        ):
            return None, {}

        # An empty mapping is still a completed bulk prefetch: it proves that
        # none of the selected rows has a live base cell.  Treating ``{}`` as
        # a cache miss turns that legitimate empty result into one point query
        # per projected experiment cell across the configured bounded page and
        # projection; the fallback queries do not receive a freshly-shrunk
        # request deadline.
        # ``None`` alone means this helper was called outside the bounded bulk
        # path and must retain the legacy point-read compatibility behavior.
        if prefetched_base_cells is not None:
            base_cell = prefetched_base_cells.get(cell.row_id)
        else:
            base_cell = Cell.objects.filter(
                row=cell.row,
                column=base_column,
                deleted=False,
                status=CellStatus.PASS.value,
            ).first()

        base_value_infos = (
            self._parse_value_infos(base_cell.value_infos)
            if base_cell
            and base_cell.value_infos
            and base_cell.status == CellStatus.PASS.value
            else {}
        )
        base_value = (
            base_cell.value
            if base_cell and base_cell.status == CellStatus.PASS.value
            else None
        )
        return base_value, base_value_infos

    def _extract_metadata(self, value_infos):
        """Extract and normalize metadata from value_infos."""
        metadata = {}
        if isinstance(value_infos.get("metadata", "{}"), str):
            metadata = json.loads(value_infos.get("metadata", "{}"))
        elif isinstance(value_infos.get("metadata", {}), dict):
            metadata = value_infos.get("metadata", {})
        return metadata

    def _process_exp_dataset_cell(
        self,
        cell,
        column,
        group_id,
        diff,
        experiment,
        base_column,
        row_id,
        index,
        prefetched_base_cells=None,
    ):
        try:
            # Extract and normalize metadata
            value_infos = self._parse_value_infos(cell.value_infos)

            metadata = self._extract_metadata(value_infos)
            reason_value = value_infos.get("reason")
            if reason_value is None and isinstance(value_infos.get("data"), dict):
                reason_value = value_infos.get("data", {}).get("response")
            if reason_value is not None and "reason" not in value_infos:
                value_infos["reason"] = reason_value

            # Get base cell data if needed for comparison
            base_value = None
            base_value_infos = {}
            if diff or row_id:
                base_value, base_value_infos = self._get_base_cell_data(
                    cell, base_column, group_id, experiment, prefetched_base_cells
                )
            base_reason_value = base_value_infos.get("reason")
            if base_reason_value is None and isinstance(
                base_value_infos.get("data"), dict
            ):
                base_reason_value = base_value_infos.get("data", {}).get("response")
            if base_reason_value is not None and "reason" not in base_value_infos:
                base_value_infos["reason"] = base_reason_value

            trace_id = value_infos.get("trace_id") or metadata.get("trace_id")
            # Prepare cell data
            cell_data = {
                "cell_value": (
                    get_diff(base_value, cell.value)
                    if diff and base_value
                    else cell.value or ""
                ),
                "status": (
                    cell.status.lower()
                    if hasattr(cell.status, "lower")
                    else cell.status
                ),
                "metadata": {
                    "response_time_ms": metadata.get("response_time", 0),
                    "token_count": metadata.get("usage", {}).get("total_tokens", 0),
                    "cost": metadata.get("cost", {}),
                    "cell_metadata": metadata,
                    "reason": reason_value,
                    **({"trace_id": trace_id} if trace_id else {}),
                },
            }

            # Add diff value if row_id is specified
            if row_id and not diff and index != 0:
                logger.info("Diffing cell value")
                cell_data["cell_diff_value"] = get_diff(base_value, cell.value)

            # Add valueInfos if there's a reason
            if (
                diff
                and base_reason_value
                and (value_infos.get("reason") or reason_value)
            ):
                cell_data["value_infos"] = {
                    "reason": get_diff(
                        base_reason_value,
                        value_infos.get("reason") or reason_value,
                    )
                }
            elif value_infos.get("reason") or reason_value:
                cell_data["value_infos"] = {
                    "reason": value_infos.get("reason") or reason_value
                }
            if trace_id:
                cell_data.setdefault("value_infos", {})["trace_id"] = trace_id

            # Preserve credit-limit / upgrade metadata so the frontend can
            # render the upgrade CTA instead of a bare error message.
            _passthrough_usage_limit_fields(cell_data, value_infos)

            return cell.row_id, str(column.id), cell_data

        except Exception as e:
            logger.error(e)
            return None, None, None

    def _process_dataset_cell(self, cell):
        try:
            value_infos = self._parse_value_infos(cell.value_infos)
            metadata = self._extract_metadata(value_infos)
            reason_value = value_infos.get("reason")
            if reason_value is None and isinstance(value_infos.get("data"), dict):
                reason_value = value_infos.get("data", {}).get("response")
            if reason_value is not None and "reason" not in value_infos:
                value_infos["reason"] = reason_value

            trace_id = value_infos.get("trace_id") or metadata.get("trace_id")
            cell_data = {
                "cell_value": cell.value or "",
                "status": (
                    cell.status.lower()
                    if hasattr(cell.status, "lower")
                    else cell.status
                ),
                "metadata": {
                    "response_time_ms": metadata.get("response_time", 0),
                    "token_count": metadata.get("usage", {}).get("total_tokens", 0),
                    "cost": metadata.get("cost", {}),
                    "cell_metadata": metadata,
                    "reason": reason_value,
                    **({"trace_id": trace_id} if trace_id else {}),
                },
                "value_infos": {
                    "reason": value_infos.get("reason") or reason_value,
                    **({"trace_id": trace_id} if trace_id else {}),
                },
            }
            # A cell reset to run again keeps value_infos until its new score
            # is written; it is no longer a score from before the edit.
            if (
                value_infos.get(SCORED_BEFORE_EDIT) is True
                and cell.status != CellStatus.RUNNING.value
            ):
                cell_data["value_infos"][SCORED_BEFORE_EDIT] = True

            _passthrough_usage_limit_fields(cell_data, value_infos)

            return cell.row_id, cell_data
        except Exception as e:
            logger.error(e)
            return None, None

    def _parse_bool(self, raw, default=False) -> bool:
        """Parse a query param value as boolean."""
        if raw is None:
            return default
        if isinstance(raw, bool):
            return raw
        return str(raw).strip().lower() in {"true", "1", "yes"}

    def _parse_value_infos(self, raw):
        """Normalize value_infos from Cell (handles dict from JSONField or JSON string)."""
        if raw is None:
            return {}
        if isinstance(raw, dict):
            return raw
        if isinstance(raw, str):
            try:
                parsed = json.loads(raw)
            except json.JSONDecodeError:
                return {}
            return parsed if isinstance(parsed, dict) else {}
        return {}

    def _search_cell_metadata(self, value, search_key):
        """Return zero-based inclusive match ranges for one returned page cell."""

        if not search_key or not isinstance(value, str):
            return None
        value_lower = value.lower()
        search_lower = search_key.lower()
        indices = []
        start = 0
        while True:
            index = value_lower.find(search_lower, start)
            if index < 0:
                break
            indices.append([index, index + len(search_lower) - 1])
            start = index + 1
        if not indices:
            return None
        return {"key_exists": True, "indices": indices}

    @validated_request(
        query_serializer=ExperimentTableRowsQuerySerializer,
        responses={
            200: ExperimentTableRowsResponseSerializer,
            413: ModelHubErrorResponseSerializer,
            422: ModelHubErrorResponseSerializer,
            503: ModelHubErrorResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
    )
    def get(self, request, experiment_id, row_id=None, *args, **kwargs):
        try:
            with bounded_dataset_read():
                return self._read_rows(request, experiment_id, row_id, *args, **kwargs)
        except DatabaseError:
            logger.exception("Bounded experiment rows read failed or timed out")
            return _bounded_experiment_read_error(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                code="dataset_read_unavailable",
                detail=(
                    "The experiment read could not finish within the server deadline."
                ),
            )

    def _read_rows(self, request, experiment_id, row_id=None, *args, **kwargs):
        deadline = BoundedDatasetReadDeadline.start()
        try:
            query = request.validated_query_data
            page_size = query["page_size"]
            current_page = query["current_page_index"]
            column_config_only = query["column_config_only"]
            diff = query["get_diff"]
            search_key = query["search"]
            assert_bounded_page(page_size=page_size, current_page_index=current_page)

            start = current_page * page_size
            end = start + page_size

            # Get specific experiment with all related data
            # Cells are deliberately absent: they are fetched only after the
            # bounded row page has been selected below.
            deadline.before_query()
            experiment = (
                _scoped_experiment_queryset(request)
                .select_related("dataset", "snapshot_dataset", "column")
                .get(id=experiment_id)
            )
            # V2 experiments link EDTs via FK (experiment_datasets),
            # V1 uses the M2M (experiments_datasets).
            is_v2 = bool(experiment.snapshot_dataset_id)

            deadline.before_query()
            attached_metrics = list(
                experiment.user_eval_template_ids.select_related("template").order_by(
                    "id"
                )[: DATASET_TABLE_EXACT_MAX_COLUMNS + 1]
            )
            if len(attached_metrics) > DATASET_TABLE_EXACT_MAX_COLUMNS:
                raise BoundedDatasetReadLimitExceeded(
                    "The experiment contains more than "
                    f"{DATASET_TABLE_EXACT_MAX_COLUMNS} evaluation metrics."
                )
            deleted_eval_metric_ids = [
                metric.id for metric in attached_metrics if metric.template.deleted
            ]

            # ── Determine dataset context ─────────────────────────────
            # V2 experiments use a snapshot dataset (rows/columns copied
            # with new IDs). All cells are stored against snapshot rows.
            if experiment.snapshot_dataset_id:
                query_dataset_id = experiment.snapshot_dataset_id
                target_column = experiment.column
            else:
                query_dataset_id = experiment.dataset_id
                target_column = experiment.column
            deadline.before_query()
            query_dataset = (
                _scoped_dataset_queryset(request).filter(id=query_dataset_id).first()
            )
            if query_dataset is None:
                return self._gm.not_found(get_error_message("DATASET_NOT_FOUND"))

            # ── Row-first pagination ──────────────────────────────────
            rows_qs = Row.no_workspace_objects.filter(
                dataset=query_dataset, deleted=False
            ).order_by("order", "id")

            # ── Apply search filter (list view only) ─────────────────
            if search_key and not row_id and not column_config_only:
                matching_cell = Cell.no_workspace_objects.filter(
                    row_id=OuterRef("pk"),
                    row__dataset=query_dataset,
                    column__dataset=query_dataset,
                    dataset=query_dataset,
                    status=CellStatus.PASS.value,
                    value__icontains=search_key,
                    deleted=False,
                )
                rows_qs = rows_qs.filter(Exists(matching_cell))

            next_row_ids = []
            if row_id:
                paginated_rows = rows_qs.filter(id=row_id)
                total_rows = 1
                total_pages = 1
                # Compute a bounded continuation window for single-row view.
                deadline.before_query()
                target_row = paginated_rows.first()
                if target_row:
                    deadline.before_query()
                    next_row_ids = list(
                        rows_qs.filter(
                            Q(order__gt=target_row.order)
                            | Q(order=target_row.order, id__gt=target_row.id)
                        )
                        .order_by("order", "id")
                        .values_list("id", flat=True)[:DATASET_ROW_ADJACENCY_MAX_ROWS]
                    )
            else:
                deadline.before_query()
                total_rows = rows_qs.count()
                total_pages = (total_rows + page_size - 1) // page_size
                paginated_rows = rows_qs[start:end]

            deadline.before_query()
            row_ids_list = list(paginated_rows.values_list("id", flat=True))
            cells_by_row: dict[Any, Any] = {
                rid: {"row_id": str(rid)} for rid in row_ids_list
            }

            # ── Prepare column sets ───────────────────────────────────
            # Allowed column source types to display from the dataset.
            # Add more SourceChoices values here to surface additional column types.
            ALLOWED_DATASET_COLUMN_SOURCES = [
                SourceChoices.OTHERS.value,
                SourceChoices.RUN_PROMPT.value,
            ]
            user_eval_metric = [
                metric for metric in attached_metrics if not metric.deleted
            ]
            deadline.before_query()
            all_columns = list(
                Column.no_workspace_objects.filter(
                    source_id__in=[str(metric.id) for metric in user_eval_metric],
                    dataset=query_dataset,
                    deleted=False,
                )
                .exclude(source_id__in=deleted_eval_metric_ids)
                .order_by("id")[: DATASET_TABLE_EXACT_MAX_COLUMNS + 1]
            )
            if len(all_columns) > DATASET_TABLE_EXACT_MAX_COLUMNS:
                raise BoundedDatasetReadLimitExceeded(
                    "The experiment contains more than "
                    f"{DATASET_TABLE_EXACT_MAX_COLUMNS} evaluation columns."
                )
            q_filter = Q(source__in=ALLOWED_DATASET_COLUMN_SOURCES)
            if target_column:
                q_filter |= Q(id=target_column.id)
            q_filter |= Q(source_id__in=[str(metric.id) for metric in user_eval_metric])
            q_filter |= Q(
                source_id__in=[
                    f"{str(column.id)}-sourceid-{str(metric.id)}"
                    for column in all_columns
                    for metric in user_eval_metric
                ]
            )
            deadline.before_query()
            dataset_other_columns = list(
                Column.no_workspace_objects.filter(
                    q_filter,
                    deleted=False,
                    dataset=query_dataset,
                )
                .exclude(source_id__in=deleted_eval_metric_ids)
                .order_by("created_at", "id")[: DATASET_TABLE_EXACT_MAX_COLUMNS + 1]
            )
            if len(dataset_other_columns) > DATASET_TABLE_EXACT_MAX_COLUMNS:
                raise BoundedDatasetReadLimitExceeded(
                    "The experiment projection contains more than "
                    f"{DATASET_TABLE_EXACT_MAX_COLUMNS} columns."
                )

            # Keep global averages out of this interactive row/config path.
            # The legacy helper materializes full columns; a bounded aggregate
            # endpoint can populate these independently in a follow-up.
            col_avgs = {}
            exp_cols_by_exp_dataset: dict[Any, Any] = {}
            all_cols = []
            edt_qs = (
                experiment.experiment_datasets.filter(deleted=False).order_by(
                    "prompt_config__order"
                )
                if is_v2
                else experiment.experiments_datasets.filter(deleted=False)
            )
            deadline.before_query()
            edt_list = list(edt_qs[: DATASET_TABLE_EXACT_MAX_COLUMNS + 1])
            if len(edt_list) > DATASET_TABLE_EXACT_MAX_COLUMNS:
                raise BoundedDatasetReadLimitExceeded(
                    "The experiment contains more than "
                    f"{DATASET_TABLE_EXACT_MAX_COLUMNS} dataset projections."
                )
            for _i, exp_dataset in enumerate(edt_list):
                deadline.before_query()
                raw_exp_cols = list(
                    Column.all_objects.filter(experiments_dataset_column=exp_dataset)
                    .select_related("dataset")
                    .order_by("created_at", "id")[: DATASET_TABLE_EXACT_MAX_COLUMNS + 1]
                )
                if len(raw_exp_cols) > DATASET_TABLE_EXACT_MAX_COLUMNS or any(
                    column.dataset_id != query_dataset.id for column in raw_exp_cols
                ):
                    raise BoundedDatasetReadLimitExceeded(
                        "An experiment dataset projection is too wide or inconsistent."
                    )
                exp_cols = [column for column in raw_exp_cols if not column.deleted]
                exp_cols_by_exp_dataset[str(exp_dataset.id)] = exp_cols
                all_cols.extend(exp_cols)

            assert_bounded_projection(
                # Count links, not only unique ids: cells and config entries are
                # processed once per EDT link below.
                column_count=len(dataset_other_columns) + len(all_cols),
                page_row_count=page_size,
            )
            projected_column_ids = {
                str(column.id) for column in [*dataset_other_columns, *all_cols]
            }
            if connection.vendor == "postgresql":
                assert_dataset_table_cells_within_limits(
                    row_ids=[str(row_id) for row_id in row_ids_list],
                    column_ids=list(projected_column_ids),
                    deadline=deadline,
                )

            # ── Bulk-load UserEvalMetric map (eliminates N+1) ─────────
            eval_id_set = set()
            for col in [*dataset_other_columns, *all_cols]:
                if col.source in [
                    SourceChoices.EXPERIMENT_EVALUATION.value,
                    SourceChoices.EVALUATION.value,
                    SourceChoices.EVALUATION_REASON.value,
                    SourceChoices.EXPERIMENT_EVALUATION_TAGS.value,
                ]:
                    eid = (
                        col.source_id.split("-sourceid-")[1]
                        if col.source_id and "-sourceid-" in col.source_id
                        else col.source_id
                    )
                    if eid:
                        eval_id_set.add(eid)

            deadline.before_query()
            eval_metrics_qs = experiment.user_eval_template_ids.select_related(
                "template"
            ).filter(id__in=list(eval_id_set), deleted=False)
            eval_metric_map: dict[str, UserEvalMetric] = {
                str(m.id): m for m in eval_metrics_qs
            }
            req_org = _request_organization(request)
            has_global_access = bool(
                req_org is not None
                and hasattr(request.user, "has_global_workspace_access")
                and request.user.has_global_workspace_access(req_org)
            )
            deadline.before_query()
            visible_template_ids = visible_eval_template_ids(
                [m.template_id for m in eval_metric_map.values() if m.template_id],
                getattr(req_org, "id", None),
                getattr(request, "workspace", None),
                has_global_workspace_access=has_global_access,
                include_unassigned=True,
            )

            # Bulk-load error/total cell counts once for errored eval columns so
            # the experiment grid header can surface exact failure counts.
            errored_eval_column_ids = [
                col.id
                for col in [*dataset_other_columns, *all_cols]
                if col.source
                in (
                    SourceChoices.EXPERIMENT_EVALUATION.value,
                    SourceChoices.EVALUATION.value,
                    SourceChoices.EVALUATION_REASON.value,
                    SourceChoices.EXPERIMENT_EVALUATION_TAGS.value,
                )
                and col.status in ERRORED_EVAL_COLUMN_STATUSES
            ]
            eval_cell_counts = {}
            if errored_eval_column_ids:
                deadline.before_query()
                eval_cell_counts = get_errored_eval_cell_counts(errored_eval_column_ids)

            # ── Build columnConfig for dataset_other_columns ──────────
            column_config = []
            deadline.before_query()
            scored_before_edit = _reference_columns_scored_before_edit(
                dataset_other_columns
            )
            for column in dataset_other_columns:
                # Skip columns associated with deleted/hidden evaluations
                if column.source in [
                    SourceChoices.EXPERIMENT_EVALUATION.value,
                    SourceChoices.EVALUATION.value,
                    SourceChoices.EVALUATION_REASON.value,
                ]:
                    eval_id_check = (
                        column.source_id.split("-sourceid-")[1]
                        if column.source_id and "-sourceid-" in column.source_id
                        else column.source_id
                    )
                    if eval_id_check and eval_id_check in [
                        str(id) for id in deleted_eval_metric_ids
                    ]:
                        continue

                col_status = column.status
                choices_map = {}
                eval_output_type = None
                eval_template_id = None
                if column.source in [
                    SourceChoices.EXPERIMENT_EVALUATION.value,
                    SourceChoices.EVALUATION.value,
                    SourceChoices.EVALUATION_REASON.value,
                ]:
                    eval_id = (
                        column.source_id.split("-sourceid-")[1]
                        if column.source_id and "-sourceid-" in column.source_id
                        else column.source_id
                    )
                    if eval_id:
                        em = eval_metric_map.get(eval_id)
                        if em and not em.deleted:
                            col_status = grid_eval_column_status(
                                em.status, column.status
                            )
                            if (
                                em.template_id
                                and str(em.template_id) in visible_template_ids
                            ):
                                choices_map = em.template.config.get("choices_map", {})
                                eval_output_type = em.template.config.get(
                                    "output", "score"
                                )
                                eval_template_id = str(em.template.id)

                base_col_config_entry = {
                    "id": str(column.id),
                    "name": column.name,
                    "origin_type": (
                        "evaluation"
                        if column.source
                        in [
                            SourceChoices.EXPERIMENT_EVALUATION.value,
                            SourceChoices.EVALUATION.value,
                            SourceChoices.EVALUATION_REASON.value,
                        ]
                        else column.source
                    ),
                    "data_type": (
                        column.data_type
                        if not is_reason_column_name(column.name)
                        else column.source
                    ),
                    "status": col_status,
                    "group": {
                        "id": (
                            str(column.source_id.split("-sourceid-")[1])
                            if is_reason_column_name(column.name)
                            and column.source_id
                            and "-sourceid-" in column.source_id
                            else (
                                str(column.source_id)
                                if column.source_id
                                and target_column
                                and str(column.id) != str(target_column.id)
                                else str(column.id)
                            )
                        ),
                        "name": eval_name_from_reason_column_name(column.name),
                        "data_type": (
                            column.data_type
                            if not is_reason_column_name(column.name)
                            else "text"
                        ),
                        "origin": (
                            "Evaluation"
                            if column.source
                            in [
                                SourceChoices.EXPERIMENT_EVALUATION.value,
                                SourceChoices.EVALUATION.value,
                                SourceChoices.EVALUATION_REASON.value,
                            ]
                            else "Dataset"
                        ),
                    },
                    "average_score": col_avgs.get(str(column.id)),
                    "dataset_id": str(query_dataset.id),
                    "choices_map": choices_map,
                    "is_base_column": (
                        target_column is not None
                        and str(column.id) == str(target_column.id)
                    ),
                    "output_type": eval_output_type,
                    "eval_template_id": eval_template_id,
                    "scored_before_edit": str(column.id) in scored_before_edit,
                }
                cell_counts = eval_cell_counts.get(column.id)
                if col_status in ERRORED_EVAL_COLUMN_STATUSES and cell_counts:
                    base_col_config_entry["metadata"] = {
                        "error_count": cell_counts["error"],
                        "cell_count": cell_counts["total"],
                    }
                column_config.append(base_col_config_entry)

            # ── Bulk-fetch dataset cells for the page ─────────────────
            if not column_config_only and row_ids_list:
                dataset_col_ids = [column.id for column in dataset_other_columns]
                deadline.before_query()
                dataset_cells = Cell.no_workspace_objects.filter(
                    row_id__in=row_ids_list,
                    row__dataset=query_dataset,
                    column_id__in=dataset_col_ids,
                    column__dataset=query_dataset,
                    deleted=False,
                    row__deleted=False,
                    column__deleted=False,
                )
                for cell in dataset_cells:
                    cell_row_id, cell_data = self._process_dataset_cell(cell)
                    if cell_row_id is not None and cell_row_id in cells_by_row:
                        cells_by_row[cell_row_id][str(cell.column_id)] = cell_data
                        search_metadata = self._search_cell_metadata(
                            cell.value, search_key
                        )
                        if search_metadata:
                            cell_data.update(search_metadata)

            # ── Build columnConfig + cells for experiment datasets ─────
            # Build experiment-dataset → (group_id, group_name) map
            exp_dataset_group_map = {}
            is_llm = getattr(experiment, "experiment_type", "llm") == "llm"
            inline_counter = 0
            seen_inline_groups = {}  # grp_id -> grp_name
            for _exp_ds in edt_list:
                deadline.checkpoint()
                try:
                    epc = _exp_ds.prompt_config
                    if is_llm and epc.prompt_version_id:
                        grp_id = str(epc.prompt_version_id)
                        pt_name = (
                            epc.prompt_template.name
                            if epc.prompt_template
                            else "prompt"
                        )
                        pv_name = (
                            epc.prompt_version.template_version
                            if epc.prompt_version
                            else ""
                        )
                        grp_name = f"{pt_name}_{pv_name}" if pv_name else pt_name
                    else:
                        messages = epc.get_messages() or []
                        msg_str = json.dumps(messages, sort_keys=True, default=str)
                        grp_id = hashlib.md5(
                            msg_str.encode(), usedforsecurity=False
                        ).hexdigest()
                        if grp_id in seen_inline_groups:
                            grp_name = seen_inline_groups[grp_id]
                        else:
                            inline_counter += 1
                            grp_name = f"p{inline_counter}"
                            seen_inline_groups[grp_id] = grp_name
                    exp_dataset_group_map[str(_exp_ds.id)] = (grp_id, grp_name)
                except Exception:
                    exp_dataset_group_map[str(_exp_ds.id)] = (
                        str(_exp_ds.id),
                        _exp_ds.name,
                    )

            # ── Pre-compute agent topology for ordering + metadata ────
            agent_edt_ids = set()
            agent_node_order = {}  # edt_id -> {node_id_str: position}
            agent_end_nodes = {}  # edt_id -> set of end node_id_str
            for _exp_ds in edt_list:
                deadline.checkpoint()
                try:
                    eac = _exp_ds.agent_config
                    edt_id_str = str(_exp_ds.id)
                    agent_edt_ids.add(edt_id_str)
                    from agent_playground.services.engine.analyzer import GraphAnalyzer

                    topology = GraphAnalyzer.analyze(eac.graph_version_id)
                    agent_node_order[edt_id_str] = {
                        str(nid): pos
                        for pos, nid in enumerate(topology.topological_order)
                    }
                    agent_end_nodes[edt_id_str] = {
                        str(nid) for nid in topology.end_node_ids
                    }
                except Exception:
                    pass  # Not an agent EDT or analysis failed

            # Use experiment.column as the base for diff comparisons
            base_column = experiment.column
            prefetched_base_cells = {}
            if (diff or row_id) and base_column and row_ids_list:
                deadline.before_query()
                base_cells_qs = Cell.no_workspace_objects.filter(
                    row_id__in=row_ids_list,
                    row__dataset=query_dataset,
                    column=base_column,
                    column__dataset=query_dataset,
                    deleted=False,
                    status=CellStatus.PASS.value,
                )
                for bc in base_cells_qs:
                    prefetched_base_cells[bc.row_id] = bc

            for i, exp_dataset in enumerate(edt_list):
                deadline.checkpoint()
                for column in exp_cols_by_exp_dataset[str(exp_dataset.id)]:
                    # Skip columns associated with deleted/hidden evaluations
                    if column.source in [
                        SourceChoices.EXPERIMENT_EVALUATION.value,
                        SourceChoices.EVALUATION_REASON.value,
                        SourceChoices.EXPERIMENT_EVALUATION_TAGS.value,
                    ]:
                        eval_id_from_source = None
                        if column.source_id and "-sourceid-" in column.source_id:
                            eval_id_from_source = column.source_id.split("-sourceid-")[
                                1
                            ]
                        if eval_id_from_source and eval_id_from_source in [
                            str(id) for id in deleted_eval_metric_ids
                        ]:
                            continue

                    col_status = column.status
                    choices_map = {}
                    # Determine origin type and group info
                    if column.source in [
                        SourceChoices.EXPERIMENT_EVALUATION.value,
                        SourceChoices.EVALUATION_REASON.value,
                    ]:
                        origin_type = "evaluation"
                        try:
                            eval_id = (
                                column.source_id.split("-sourceid-")[1]
                                if column.source_id
                                else None
                            )
                            em = eval_metric_map.get(eval_id) if eval_id else None
                            if em:
                                col_status = grid_eval_column_status(
                                    em.status, column.status
                                )
                                readable = bool(
                                    em.template_id
                                    and str(em.template_id) in visible_template_ids
                                )
                                data_type = (
                                    infer_eval_result_column_data_type(em.template)
                                    if readable
                                    else column.data_type
                                )
                                choices_map = (
                                    em.template.config.get("choices_map", {})
                                    if readable
                                    else {}
                                )
                                group = {
                                    "id": str(eval_id),
                                    "name": em.name,
                                    "data_type": data_type,
                                    "origin": "Evaluation",
                                }
                            else:
                                group = {}
                        except (IndexError, AttributeError):
                            group = {}
                    elif (
                        column.source == SourceChoices.EXPERIMENT_EVALUATION_TAGS.value
                    ):
                        origin_type = "evaluation_tags"
                        try:
                            eval_id = (
                                column.source_id.split("-sourceid-")[1]
                                if column.source_id
                                else None
                            )
                            em = eval_metric_map.get(eval_id) if eval_id else None
                            if em:
                                col_status = grid_eval_column_status(
                                    em.status, column.status
                                )
                                group = {
                                    "id": str(eval_id),
                                    "name": em.name + "-tags",
                                    "data_type": "array",
                                    "origin": origin_type,
                                }
                            else:
                                group = {}
                        except (IndexError, AttributeError):
                            group = {}
                    else:
                        origin_type = column.source
                        if target_column and str(column.id) == str(target_column.id):
                            grp_id = str(column.id)
                            grp_name = column.name
                        else:
                            grp_id, grp_name = exp_dataset_group_map.get(
                                str(exp_dataset.id),
                                (str(column.id), column.name),
                            )
                        group = {
                            "id": grp_id,
                            "name": grp_name,
                            "data_type": (
                                column.data_type
                                if not is_reason_column_name(column.name)
                                else "text"
                            ),
                            "origin": "Experiment",
                        }
                    # Add column config
                    col_config_entry = {
                        "id": str(column.id),
                        "name": column.name,
                        "origin_type": origin_type,
                        "data_type": (
                            column.data_type
                            if not is_reason_column_name(column.name)
                            else "text"
                        ),
                        "status": col_status,
                        "group": group,
                        "average_score": (
                            col_avgs.get(str(column.id)) if column_config_only else None
                        ),
                        "dataset_id": str(exp_dataset.id),
                        "choices_map": choices_map,
                    }
                    if origin_type in ("evaluation", "evaluation_tags"):
                        col_config_entry["source_id"] = str(exp_dataset.id)
                        cell_counts = eval_cell_counts.get(column.id)
                        if col_status in ERRORED_EVAL_COLUMN_STATUSES and cell_counts:
                            col_config_entry["metadata"] = {
                                "error_count": cell_counts["error"],
                                "cell_count": cell_counts["total"],
                            }
                    elif column.source_id:
                        col_config_entry["source_id"] = str(column.source_id)

                    # Add agent metadata (only for prompt/experiment columns, not evaluations)
                    edt_id_str = str(exp_dataset.id)
                    if edt_id_str in agent_edt_ids and origin_type not in (
                        "evaluation",
                        "evaluation_tags",
                    ):
                        node_id = (column.metadata or {}).get("node_id")
                        col_config_entry["is_agent"] = True
                        col_config_entry["is_final"] = (
                            node_id in agent_end_nodes.get(edt_id_str, set())
                            if node_id
                            else False
                        )

                    column_config.append(col_config_entry)

                if column_config_only:
                    continue

                # ── Bulk-fetch experiment cells for this exp_dataset ───
                exp_col_ids = [
                    column.id for column in exp_cols_by_exp_dataset[str(exp_dataset.id)]
                ]
                if row_ids_list and exp_col_ids:
                    deadline.before_query()
                    exp_cells = Cell.no_workspace_objects.filter(
                        row_id__in=row_ids_list,
                        row__dataset=query_dataset,
                        column_id__in=exp_col_ids,
                        column__dataset=query_dataset,
                        deleted=False,
                        row__deleted=False,
                        column__deleted=False,
                    ).select_related("row", "column")

                    # Build column lookup for group_id
                    col_group_map = {}
                    for config in column_config:
                        col_group_map[config.get("id")] = config.get("group", {}).get(
                            "id"
                        )

                    for cell in exp_cells:
                        group_id = col_group_map.get(str(cell.column_id))
                        cell_row_id, column_id, cell_data = (
                            self._process_exp_dataset_cell(
                                cell,
                                cell.column,
                                group_id,
                                diff,
                                experiment,
                                base_column,
                                row_id,
                                i,
                                prefetched_base_cells,
                            )
                        )
                        if (
                            cell_row_id is not None
                            and column_id is not None
                            and cell_row_id in cells_by_row
                        ):
                            cells_by_row[cell_row_id][column_id] = cell_data
                            search_metadata = self._search_cell_metadata(
                                cell.value, search_key
                            )
                            if search_metadata:
                                cell_data.update(search_metadata)

            # ── Order columns by canonical column_order ────────────
            if is_v2 and query_dataset.column_order:
                _order_map = {
                    uid: idx for idx, uid in enumerate(query_dataset.column_order)
                }
                column_config.sort(
                    key=lambda c: _order_map.get(
                        c["id"], len(query_dataset.column_order)
                    )
                )

            if column_config_only:
                # Determine experiment-level output format (uniform across all prompt configs)
                experiment_output_format = _rows_output_format(
                    experiment, is_v2, deadline
                )

                response_data = {
                    "column_config": column_config,
                    "output_format": experiment_output_format,
                    "status": shown_status(experiment),
                }
                assert_dataset_table_response_within_limits(response_data)
                deadline.checkpoint()
                return self._gm.success_response(response_data)

            # Build table_data in stable row order
            table_data = [cells_by_row[rid] for rid in row_ids_list]

            # Determine experiment-level output format (uniform across all prompt configs)
            experiment_output_format = _rows_output_format(experiment, is_v2, deadline)

            deadline.before_query()
            descriptions = {
                str(eval.id): eval.template.description
                for eval in experiment.user_eval_template_ids.select_related("template")
                .filter(
                    _readable_eval_template_filter(request),
                    deleted=False,
                    template__deleted=False,
                )
                .all()
            }
            response_data = {
                "column_config": column_config,
                "table": table_data,
                "metadata": {
                    "total_rows": total_rows,
                    "dataset": str(query_dataset.id),
                    "dataset_name": query_dataset.name,
                    "column": str(target_column.id) if target_column else None,
                    "total_pages": total_pages,
                    "description": descriptions,
                },
                "output_format": experiment_output_format,
            }
            if row_id:
                response_data["next_row_ids"] = next_row_ids

            response_data["status"] = shown_status(experiment)
            assert_dataset_table_response_within_limits(response_data)
            deadline.checkpoint()
            return self._gm.success_response(response_data)

        except ExperimentsTable.DoesNotExist:
            return self._gm.not_found(get_error_message("EXPERIMENT_NOT_FOUND"))
        except BoundedDatasetPageDepthExceeded as e:
            return _bounded_experiment_read_error(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                code="page_depth_exceeded",
                detail=str(e),
            )
        except (BoundedDatasetReadLimitExceeded, DatasetTableExactLimitExceeded) as e:
            return _bounded_experiment_read_error(
                status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                code="dataset_read_limit_exceeded",
                detail=str(e),
            )
        except (BoundedDatasetReadDeadlineExceeded, DatabaseError) as error:
            if isinstance(error, DatabaseError):
                transaction.set_rollback(True)
            logger.exception("Bounded experiment rows read failed or timed out")
            return _bounded_experiment_read_error(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                code="dataset_read_unavailable",
                detail="The experiment read could not finish within the server deadline.",
            )
        except Exception as e:
            logger.exception(f"Error in fetching experiment: {str(e)}")
            return self._gm.bad_request(get_error_message("FAILED_TO_GET_EXP"))


class GetRowDiffView(APIView):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    def _parse_value_infos(self, raw):
        if not raw:
            return None
        if isinstance(raw, str):
            try:
                return json.loads(raw)
            except json.JSONDecodeError:
                return None
        return raw

    @validated_request(
        request_serializer=DatasetRowDiffRequestSerializer,
        responses={
            200: ExperimentRowDiffResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    def post(self, request):
        try:
            data = request.validated_data
            experiment_id = str(data["experiment_id"])
            all_column_ids = [str(column_id) for column_id in data["column_ids"]]
            row_ids = [str(row_id) for row_id in data["row_ids"]]
            compare_column_ids = [
                str(column_id) for column_id in data["compare_column_ids"]
            ]

            organization = _request_organization(request)
            experiment = (
                _scoped_experiment_queryset(request, organization)
                .select_related("dataset")
                .filter(id=experiment_id)
                .first()
            )
            if not experiment:
                return self._gm.not_found(get_error_message("EXPERIMENT_NOT_FOUND"))

            requested_column_ids = set(all_column_ids) | set(compare_column_ids)
            valid_column_ids = {
                str(column_id)
                for column_id in Column.objects.filter(
                    id__in=requested_column_ids,
                    dataset_id=experiment.dataset_id,
                    deleted=False,
                ).values_list("id", flat=True)
            }
            if requested_column_ids - valid_column_ids:
                return self._gm.bad_request("Columns not found in experiment dataset.")

            valid_row_ids = {
                str(row_id)
                for row_id in Row.objects.filter(
                    id__in=row_ids,
                    dataset_id=experiment.dataset_id,
                    deleted=False,
                ).values_list("id", flat=True)
            }
            if set(row_ids) - valid_row_ids:
                return self._gm.bad_request("Rows not found in experiment dataset.")

            experiment_column_ids = {
                str(column_id)
                for column_id in ExperimentDatasetTable.objects.filter(
                    Q(experiments_datasets_created=experiment)
                    | Q(experiment=experiment),
                    deleted=False,
                ).values_list("columns__id", flat=True)
                if column_id
            }
            if (
                experiment_column_ids
                and set(compare_column_ids) - experiment_column_ids
            ):
                return self._gm.bad_request("Columns not found in experiment.")

            base_column_id = next(
                (
                    column_id
                    for column_id in compare_column_ids
                    if not experiment_column_ids or column_id in experiment_column_ids
                ),
                None,
            )
            base_column = (
                Column.objects.filter(
                    id=base_column_id,
                    dataset_id=experiment.dataset_id,
                    deleted=False,
                ).first()
                if base_column_id
                else None
            )
            if not base_column:
                return self._gm.bad_request(get_error_message("COLUMN_NOT_FOUND"))

            other_column_ids = [
                col_id for col_id in compare_column_ids if col_id != str(base_column.id)
            ]
            cells = list(
                Cell.objects.filter(
                    dataset_id=experiment.dataset_id,
                    row_id__in=row_ids,
                    column_id__in=all_column_ids,
                    deleted=False,
                    row__deleted=False,
                    column__deleted=False,
                ).select_related("row", "column")
            )

            cell_map = {}
            for cell in cells:
                cell_map[str(cell.column_id), str(cell.row_id)] = cell
            diff_data = {}
            for row_id in row_ids:
                diff_data[row_id] = {}
                for column_id in all_column_ids:
                    current_cell = cell_map.get((column_id, row_id))
                    if not current_cell:
                        continue
                    base_cell = cell_map.get((str(base_column.id), str(row_id)))
                    diff_data[row_id][column_id] = {
                        "cell_value": current_cell.value,
                        "cell_diff_value": (
                            get_diff(base_cell.value, current_cell.value)
                            if column_id in other_column_ids
                            and base_cell
                            and (
                                base_cell.status == CellStatus.PASS.value
                                and current_cell.status == CellStatus.PASS.value
                            )
                            else None
                        ),
                        "status": current_cell.status,
                        "value_infos": self._parse_value_infos(
                            current_cell.value_infos
                        ),
                    }

            return self._gm.success_response(diff_data)
        except Exception as e:
            logger.exception(f"ERROR IN GET ROW DIFF {e}")
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_GET_ROW_DIFF")
            )


class GetRowDiffV2View(APIView):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    # The experiment's row panel reads its cells here; nothing is stored.
    @read_only_post
    @validated_request(
        request_serializer=DatasetRowDiffRequestSerializer,
        responses={
            200: ExperimentRowDiffResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    def post(self, request):
        try:
            data = request.validated_data
            experiment_id = str(data["experiment_id"])
            all_column_ids = [str(column_id) for column_id in data["column_ids"]]
            row_ids = [str(row_id) for row_id in data["row_ids"]]
            compare_column_ids = [
                str(column_id) for column_id in data["compare_column_ids"]
            ]

            organization = _request_organization(request)
            experiment = (
                _scoped_experiment_queryset(request, organization)
                .select_related("column", "dataset", "snapshot_dataset")
                .filter(id=experiment_id)
                .first()
            )
            if not experiment:
                return self._gm.bad_request("Experiment not found.")

            if not experiment.snapshot_dataset_id:
                return self._gm.bad_request(
                    "This endpoint is for V2 experiments only. "
                    "Use the v1 row-diff endpoint instead."
                )

            snapshot_dataset_id = str(experiment.snapshot_dataset_id)
            requested_column_ids = set(all_column_ids) | set(compare_column_ids)
            valid_column_ids = {
                str(column_id)
                for column_id in Column.objects.filter(
                    id__in=requested_column_ids,
                    dataset_id=snapshot_dataset_id,
                    deleted=False,
                ).values_list("id", flat=True)
            }
            invalid_column_ids = requested_column_ids - valid_column_ids
            if invalid_column_ids:
                return self._gm.bad_request("Columns not found in experiment snapshot.")

            valid_row_ids = {
                str(row_id)
                for row_id in Row.objects.filter(
                    id__in=row_ids,
                    dataset_id=snapshot_dataset_id,
                    deleted=False,
                ).values_list("id", flat=True)
            }
            invalid_row_ids = set(row_ids) - valid_row_ids
            if invalid_row_ids:
                return self._gm.bad_request("Rows not found in experiment snapshot.")

            base_column = experiment.column
            if base_column and str(base_column.dataset_id) != snapshot_dataset_id:
                base_column = Column.objects.filter(
                    dataset_id=snapshot_dataset_id,
                    source_id=str(base_column.id),
                    deleted=False,
                ).first()
            compare_column_id_set = set(compare_column_ids)
            cells = list(
                Cell.objects.filter(
                    dataset_id=snapshot_dataset_id,
                    row_id__in=row_ids,
                    column_id__in=all_column_ids,
                    deleted=False,
                    row__deleted=False,
                    column__deleted=False,
                ).select_related("row", "column")
            )

            cell_map = {}
            for cell in cells:
                cell_map[str(cell.column_id), str(cell.row_id)] = cell
            diff_data = {}
            for row_id in row_ids:
                diff_data[row_id] = {}
                for column_id in all_column_ids:
                    current_cell = cell_map.get((column_id, row_id))
                    if not current_cell:
                        continue
                    base_cell = (
                        cell_map.get((str(base_column.id), str(row_id)))
                        if base_column
                        else None
                    )
                    diff_data[row_id][column_id] = {
                        "cell_value": current_cell.value,
                        "cell_diff_value": (
                            get_diff(base_cell.value, current_cell.value)
                            if column_id in compare_column_id_set
                            and base_cell
                            and base_cell.status == CellStatus.PASS.value
                            and current_cell.status == CellStatus.PASS.value
                            else None
                        ),
                        "status": current_cell.status,
                        "value_infos": (
                            json.loads(current_cell.value_infos)
                            if isinstance(current_cell.value_infos, str)
                            and current_cell.value_infos
                            else current_cell.value_infos
                        ),
                    }

            return self._gm.success_response(diff_data)
        except Exception as e:
            logger.exception(f"ERROR IN GET ROW DIFF V2 {e}")
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_GET_ROW_DIFF")
            )


class ExperimentListAPIView(generics.ListAPIView):
    _gm = GeneralMethods()
    serializer_class = ExperimentListSerializer
    # Only names the model; every request builds its own scoped queryset.
    queryset = ExperimentsTable.objects.none()
    permission_classes = [IsAuthenticated]
    filter_backends = [DjangoFilterBackend, OrderingFilter, SearchFilter]
    filterset_class = ExperimentFilter
    ordering_fields = ["created_at"]
    pagination_class = ExtendedPageNumberPagination
    search_fields = ["name", "status"]

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return ExperimentsTable.objects.none()
        # Experiments inherit tenancy through their dataset, not a direct field.
        queryset = with_failed_recorded_runs(
            _filtered_experiment_list(
                self.request,
                _scoped_experiment_queryset(self.request, listed_only=True),
            ).annotate(rerun_waits=rerun_waits())
        )
        dataset_id = self.request.query_params.get("dataset_id")
        if dataset_id:
            queryset = queryset.filter(dataset_id=dataset_id)
        return queryset

    def list(self, request, *args, **kwargs):
        try:
            queryset = self.filter_queryset(self.get_queryset())
            page = self.paginate_queryset(queryset)
            if page is not None:
                serializer = self.get_serializer(page, many=True)
                return self.get_paginated_response(serializer.data)
            serializer = self.get_serializer(queryset, many=True)
            return self._gm.success_response(serializer.data)
        except APIException:
            raise
        except Exception as e:
            logger.exception(f"Error in fetching experiment: {str(e)}")
            return self._gm.bad_request(get_error_message("FAILED_TO_GET_EXPs"))


class ExperimentStatsView(APIView):
    _gm = GeneralMethods()
    renderer_classes = (JSONRenderer,)
    permission_classes = [IsAuthenticated]

    @swagger_auto_schema(
        responses={200: ExperimentStatsResponseSerializer, **MODEL_HUB_ERROR_RESPONSES}
    )
    def get(self, request, experiment_id):
        organization = _request_organization(request)
        try:
            experiment = (
                _scoped_experiment_queryset(request, organization)
                .prefetch_related(
                    "experiments_datasets",
                    "experiments_datasets__columns",
                    "user_eval_template_ids",
                    "dataset",
                )
                .get(id=experiment_id)
            )

            # Enforce organization isolation
            if experiment.dataset.organization_id != organization.id:
                return self._gm.not_found("Experiment not found")

            # Initialize response structure
            column_config = []
            table_data = []
            averages: defaultdict[str, dict[str, Any]] = defaultdict(dict)

            # Get IDs of deleted eval templates to exclude their columns
            # Only hide evaluations when template is deleted (delete_column=True was used)
            deleted_eval_metric_ids = list(
                experiment.user_eval_template_ids.filter(
                    template__deleted=True
                ).values_list("id", flat=True)
            )

            columns = Column.objects.filter(dataset=experiment.dataset, deleted=False)
            base_column = (
                columns.filter(id=experiment.column.id).first()
                if experiment.column
                else None
            )
            eval_metric_ids = (
                experiment.user_eval_template_ids.filter(template__deleted=False)
                .select_related("template")
                .all()
            )
            eval_metric_map_stats = {str(m.id): m for m in eval_metric_ids}

            if base_column:
                row_data = {
                    "dataset_id": str(experiment.dataset.id),
                    "experiment_dataset_name": base_column.name,
                    "average_response_time": 0,
                    "prompt_token": 0,
                    "completion_token": 0,
                    "total_token": 0,
                }
                # Process columns and collect metrics
                total_response_time = 0
                valid_cells_count = 0

                cells = Cell.objects.filter(
                    column_id=str(base_column.id),
                    dataset_id=str(experiment.dataset.id),
                    deleted=False,
                    row__deleted=False,
                    column__deleted=False,
                )

                for cell in cells:
                    try:
                        value_infos = (
                            json.loads(cell.value_infos) if cell.value_infos else {}
                        )
                        metadata = (
                            value_infos.get("metadata", {})
                            if isinstance(value_infos.get("metadata"), dict)
                            else json.loads(value_infos.get("metadata", "{}"))
                        )
                        usage = metadata.get("usage", {})

                        if usage:
                            # Safely add token counts with default 0 for None values
                            row_data["prompt_token"] += usage.get("prompt_tokens") or 0
                            row_data["completion_token"] += (
                                usage.get("completion_tokens") or 0
                            )
                            row_data["total_token"] += usage.get("total_tokens") or 0

                            # Safely add response time
                            response_time = metadata.get("response_time")
                            if response_time is not None:
                                total_response_time += response_time
                                valid_cells_count += 1
                    except (json.JSONDecodeError, AttributeError, TypeError):
                        continue

                if valid_cells_count > 0:
                    row_data["average_response_time"] = round(
                        total_response_time / valid_cells_count, 2
                    )

                # Process run prompt columns for token usage
                dataset_cols = columns.filter(
                    source__in=[
                        SourceChoices.EVALUATION.value,
                        SourceChoices.EVALUATION_TAGS.value,
                    ],
                    source_id__in=[str(uuid.id) for uuid in eval_metric_ids],
                ).exclude(source_id__in=[str(id) for id in deleted_eval_metric_ids])
                for column in dataset_cols:
                    # Add to column config if not already added
                    last_cell = column.cell_set.filter(
                        deleted=False, row__deleted=False, column__deleted=False
                    ).last()
                    status = last_cell.status if last_cell else "NotStarted"
                    name = column.name
                    name_present = any(col["name"] == name for col in column_config)

                    if not name_present:
                        col_entry = {
                            "status": (
                                status if isinstance(status, str) else str(status)
                            ),
                            "name": name,
                        }
                        em = eval_metric_map_stats.get(str(column.source_id))
                        if em:
                            col_entry["output_type"] = em.template.config.get(
                                "output", "score"
                            )
                            col_entry["eval_template_id"] = str(em.template.id)
                        column_config.append(col_entry)

                    # Add evaluation score to row data
                    try:
                        avg_score = calculate_column_average(column.id)
                        if isinstance(avg_score, dict):
                            row_data[name] = avg_score.get("average", 0)
                            averages[str(row_data["dataset_id"])][name] = {
                                **avg_score,
                                "column": column,
                            }
                        else:
                            row_data[name] = (
                                float(avg_score) if avg_score is not None else 0
                            )
                    except (TypeError, ValueError):
                        row_data[name] = 0

                table_data.append(row_data)

            # Process each experiment dataset
            for exp_dataset in experiment.experiments_datasets.all():
                columns = exp_dataset.columns.filter(deleted=False)

                # Initialize row data with default values
                row_data = {
                    "dataset_id": str(exp_dataset.id),
                    "experiment_dataset_name": exp_dataset.name,
                    "average_response_time": 0,
                    "prompt_token": 0,
                    "completion_token": 0,
                    "total_token": 0,
                }

                # Process columns and collect metrics
                total_response_time = 0
                valid_cells_count = 0

                # Process run prompt columns for token usage
                run_exp_columns = columns.filter(
                    source_id=str(exp_dataset.id), source=SourceChoices.EXPERIMENT.value
                )
                for column in run_exp_columns:
                    cells = column.cell_set.filter(
                        deleted=False, row__deleted=False, column__deleted=False
                    )

                    for cell in cells:
                        try:
                            value_infos = (
                                json.loads(cell.value_infos) if cell.value_infos else {}
                            )
                            metadata = (
                                value_infos.get("metadata", {})
                                if isinstance(value_infos.get("metadata"), dict)
                                else json.loads(value_infos.get("metadata", "{}"))
                            )
                            usage = metadata.get("usage", {})

                            if usage:
                                # Safely add token counts with default 0 for None values
                                row_data["prompt_token"] += (
                                    usage.get("prompt_tokens") or 0
                                )
                                row_data["completion_token"] += (
                                    usage.get("completion_tokens") or 0
                                )
                                row_data["total_token"] += (
                                    usage.get("total_tokens") or 0
                                )

                                # Safely add response time
                                response_time = metadata.get("response_time")
                                if response_time is not None:
                                    total_response_time += response_time
                                    valid_cells_count += 1
                        except (json.JSONDecodeError, AttributeError, TypeError):
                            continue

                # Calculate average response time
                if valid_cells_count > 0:
                    row_data["average_response_time"] = round(
                        total_response_time / valid_cells_count, 2
                    )

                # Process evaluation columns
                eval_columns = columns.filter(
                    source__in=[
                        SourceChoices.EXPERIMENT_EVALUATION.value,
                        SourceChoices.EXPERIMENT_EVALUATION_TAGS.value,
                    ],
                    source_id__startswith=str(exp_dataset.id),
                )
                for column in eval_columns:
                    # Skip columns associated with deleted/hidden evaluations
                    if column.source in [
                        SourceChoices.EXPERIMENT_EVALUATION.value,
                        SourceChoices.EXPERIMENT_EVALUATION_TAGS.value,
                    ]:
                        eval_id_from_source = None
                        if column.source_id and "-sourceid-" in column.source_id:
                            eval_id_from_source = column.source_id.split("-sourceid-")[
                                1
                            ]

                        # Skip if this column belongs to a deleted/hidden evaluation
                        if eval_id_from_source and eval_id_from_source in [
                            str(id) for id in deleted_eval_metric_ids
                        ]:
                            continue

                    # Add to column config if not already added
                    last_cell = column.cell_set.filter(
                        deleted=False, row__deleted=False, column__deleted=False
                    ).last()
                    status = last_cell.status if last_cell else "NotStarted"
                    name = column.name.split(f"-{exp_dataset.name}")[0]
                    name_present = any(
                        col["name"].split(f"-{exp_dataset.name}")[0] == name
                        for col in column_config
                    )

                    if not name_present:
                        reverse = False
                        eval_output_type = None
                        eval_tmpl_id = None
                        if column.source in [
                            SourceChoices.EXPERIMENT_EVALUATION.value,
                            SourceChoices.EVALUATION.value,
                        ]:
                            user_eval_id = (
                                column.source_id.split("-sourceid-")[1]
                                if column.source
                                == SourceChoices.EXPERIMENT_EVALUATION.value
                                else column.source_id
                            )
                            em = eval_metric_map_stats.get(str(user_eval_id))
                            if em:
                                from model_hub.services.experiment_defaults import (
                                    declared_higher_is_better,
                                )

                                declared = declared_higher_is_better(
                                    em.config, template=em.template
                                )
                                reverse = (
                                    not declared
                                    if type(declared) is bool
                                    else em.template.config.get("reverse_output", False)
                                )
                                eval_output_type = em.template.config.get(
                                    "output", "score"
                                )
                                eval_tmpl_id = str(em.template.id)
                            else:
                                try:
                                    found_em = UserEvalMetric.objects.select_related(
                                        "template"
                                    ).get(id=user_eval_id)
                                    from model_hub.services.experiment_defaults import (
                                        declared_higher_is_better,
                                    )

                                    declared = declared_higher_is_better(
                                        found_em.config, template=found_em.template
                                    )
                                    reverse = (
                                        not declared
                                        if type(declared) is bool
                                        else found_em.template.config.get(
                                            "reverse_output", False
                                        )
                                    )
                                    eval_output_type = found_em.template.config.get(
                                        "output", "score"
                                    )
                                    eval_tmpl_id = str(found_em.template.id)
                                except UserEvalMetric.DoesNotExist:
                                    reverse = False
                        column_config.append(
                            {
                                "status": (
                                    status if isinstance(status, str) else str(status)
                                ),
                                "name": column.name.split(f"-{exp_dataset.name}")[0],
                                "reverse_output": reverse,
                                "output_type": eval_output_type,
                                "eval_template_id": eval_tmpl_id,
                            }
                        )

                    # Add evaluation score to row data
                    try:
                        avg_score = calculate_column_average(column.id)
                        if isinstance(avg_score, dict):
                            row_data[name] = avg_score.get("average", 0)
                            averages[str(row_data["dataset_id"])][name] = {
                                **avg_score,
                                "column": column,
                            }
                        else:
                            row_data[name] = (
                                float(avg_score) if avg_score is not None else 0
                            )
                    except (TypeError, ValueError):
                        row_data[name] = 0

                    cells = column.cell_set.filter(
                        deleted=False, row__deleted=False, column__deleted=False
                    )

                    for cell in cells:
                        try:
                            value_infos = (
                                json.loads(cell.value_infos) if cell.value_infos else {}
                            )
                            metadata = (
                                value_infos.get("metadata", {})
                                if isinstance(value_infos.get("metadata"), dict)
                                else json.loads(value_infos.get("metadata", "{}"))
                            )
                            usage = metadata.get("usage", {})

                            if usage:
                                # Safely add token counts with default 0 for None values
                                row_data["prompt_token"] += (
                                    usage.get("prompt_tokens") or 0
                                )
                                row_data["completion_token"] += (
                                    usage.get("completion_tokens") or 0
                                )
                                row_data["total_token"] += (
                                    usage.get("total_tokens") or 0
                                )

                                # Safely add response time
                                response_time = metadata.get("response_time")
                                if response_time is not None:
                                    total_response_time += response_time
                                    valid_cells_count += 1
                        except (json.JSONDecodeError, AttributeError, TypeError):
                            continue

                    # Calculate average response time
                    if valid_cells_count > 0:
                        row_data["average_response_time"] = round(
                            total_response_time / valid_cells_count, 2
                        )

                table_data.append(row_data)

            # Sort table data by average scores and add ranks
            isWinnerChosen = False
            if table_data:
                # Calculate overall score for each row (average of all evaluation scores)
                for row in table_data:
                    rank_id = (
                        row["dataset_id"]
                        if ExperimentComparison.objects.filter(
                            experiment_id=experiment_id,
                            experiment_dataset_id=row["dataset_id"],
                        ).exists()
                        else None
                    )
                    comparison = ExperimentComparison.objects.filter(
                        experiment_id=experiment_id,
                        experiment_dataset_id=rank_id,
                        deleted=False,
                    ).first()
                    row["rank"] = comparison.rank if comparison else None
                    if not isWinnerChosen:
                        isWinnerChosen = True if row["rank"] else False

            if getattr(request, "mcp_response", False):
                _explain_averages(
                    table_data, column_config, averages, experiment.dataset
                )

            return self._gm.success_response(
                {
                    "column_config": column_config,
                    "table_data": table_data,
                    "metadata": {"is_winner_chosen": isWinnerChosen},
                }
            )

        except ExperimentsTable.DoesNotExist:
            return self._gm.not_found(get_error_message("EXPERIMENT_NOT_FOUND"))
        except Exception as e:
            logger.exception(f"Error in fetching experiment's details: {str(e)}")
            return self._gm.bad_request(get_error_message("FAILED_TO_GET_EXP_DATA"))


def _experiment_snapshot_reference_column(experiment, snapshot_columns):
    """Resolve current snapshot FKs, with provenance fallback for older rows.

    Both lookups stay inside the caller's live snapshot column queryset.
    """
    if not experiment.column_id:
        return None
    return (
        snapshot_columns.filter(pk=experiment.column_id).first()
        or snapshot_columns.filter(source_id=str(experiment.column_id)).first()
    )


def _explain_averages(table_data, column_config, averages, snapshot_dataset):
    """Add what an agent needs to trust an average: how many rows it is made of.

    A failed or unfinished row is in no average, so a variant that failed on the
    hard rows can look best. A Choices evaluator without numbers averages to its
    share of finished rows, always 100: that is no score. Its cells, and those of a
    composite evaluator, can still hold one, and then that is the average. This
    table names a variant's ID ``dataset_id``, which no dataset tool accepts.
    """
    rows = Row.objects.filter(dataset=snapshot_dataset, deleted=False).count()
    words = {
        column["name"]
        for column in column_config
        if column.get("output_type") in ("choices", "reason")
    }
    for variant in table_data:
        variant_id = variant.pop("dataset_id")
        scored = averages.get(variant_id, {})
        for name, average in list(scored.items()):
            if average.get("average") is not None and (
                name not in words or average.get("is_numeric_eval")
            ):
                continue
            scores = _saved_scores(average["column"], plain=name not in words)
            if scores:
                variant[name] = round(100 * sum(scores) / len(scores), 2)
                scored[name] = {"valid_rows": len(scores)}
                continue
            variant[name] = None
            if average.get("total_rows") and not average.get("valid_rows"):
                # Finished rows without a score: 0 would read as "no result yet".
                del scored[name]
        variant.update(
            variant_id=variant_id,
            rows=rows,
            scored_rows={
                name: average.get("valid_rows", 0) for name, average in scored.items()
            },
        )


def _saved_scores(column, *, plain):
    """The scores from 0 to 1 that an evaluator saved in its finished cells.

    A label with a score is stored as the text of {"score": 0.75, "choice": "good"}.
    ``plain``: a cell that is only a number is a score too. For a Choices evaluator
    it is a label.
    """
    scores = []
    for value in column.cell_set.filter(
        deleted=False, row__deleted=False, status=CellStatus.PASS.value
    ).values_list("value", flat=True):
        try:
            value = ast.literal_eval(value)
        except (ValueError, SyntaxError, TypeError):
            continue
        if isinstance(value, dict):
            value = value.get("score")
        elif not plain:
            continue
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            scores.append(value)
    return scores


class ExperimentStatsV2View(APIView):
    """Stats view for V2 experiments that read from snapshot_dataset."""

    _gm = GeneralMethods()
    renderer_classes = (JSONRenderer,)
    permission_classes = [IsAuthenticated]

    @swagger_auto_schema(
        responses={200: ExperimentStatsResponseSerializer, **MODEL_HUB_ERROR_RESPONSES}
    )
    def get(self, request, experiment_id):
        from model_hub.utils.workspace_scope import request_organization

        organization = request_organization(request)
        if organization is None:
            return self._gm.not_found("Experiment not found")
        try:
            experiment = (
                _scoped_experiment_queryset(request, organization)
                .select_related("column", "dataset", "snapshot_dataset")
                .prefetch_related(
                    "experiment_datasets",
                    "experiment_datasets__columns",
                    "user_eval_template_ids",
                )
                .get(id=experiment_id)
            )

            snapshot_dataset = experiment.snapshot_dataset
            if not experiment.snapshot_dataset_id or snapshot_dataset is None:
                if experiment.dataset_id:
                    return ExperimentStatsView().get(request, experiment_id)
                return self._gm.success_response(
                    {
                        "column_config": [],
                        "table_data": [],
                        "metadata": {"is_winner_chosen": False},
                    }
                )

            # Initialize response structure
            column_config = []
            table_data = []
            averages: defaultdict[str, dict[str, Any]] = defaultdict(dict)

            # Get IDs of deleted eval templates to exclude their columns
            deleted_eval_metric_ids = list(
                experiment.user_eval_template_ids.filter(
                    template__deleted=True
                ).values_list("id", flat=True)
            )

            # Resolve base column inside the snapshot dataset.
            # Wizard-created V2 experiments point experiment.column directly to
            # the snapshot copy; older experiments may point to the original
            # dataset column whose snapshot copy has source_id == str(col.id).
            snapshot_columns = Column.objects.filter(
                dataset=snapshot_dataset, deleted=False
            )
            base_column = _experiment_snapshot_reference_column(
                experiment, snapshot_columns
            )

            eval_metric_ids = (
                experiment.user_eval_template_ids.filter(template__deleted=False)
                .select_related("template")
                .all()
            )
            eval_metric_map_stats = {str(m.id): m for m in eval_metric_ids}

            # ── Base column stats (if present) ───────────────────────
            if base_column:
                row_data = {
                    "dataset_id": str(snapshot_dataset.id),
                    "experiment_dataset_name": base_column.name,
                    "average_response_time": 0,
                    "prompt_token": 0,
                    "completion_token": 0,
                    "total_token": 0,
                }
                total_response_time = 0
                valid_cells_count = 0

                cells = Cell.objects.filter(
                    column_id=str(base_column.id),
                    dataset_id=str(snapshot_dataset.id),
                    deleted=False,
                    row__deleted=False,
                    column__deleted=False,
                )

                for cell in cells:
                    try:
                        value_infos = (
                            json.loads(cell.value_infos) if cell.value_infos else {}
                        )
                        metadata = (
                            value_infos.get("metadata", {})
                            if isinstance(value_infos.get("metadata"), dict)
                            else json.loads(value_infos.get("metadata", "{}"))
                        )
                        usage = metadata.get("usage", {})

                        if usage:
                            row_data["prompt_token"] += usage.get("prompt_tokens") or 0
                            row_data["completion_token"] += (
                                usage.get("completion_tokens") or 0
                            )
                            row_data["total_token"] += usage.get("total_tokens") or 0

                            response_time = metadata.get("response_time")
                            if response_time is not None:
                                total_response_time += response_time
                                valid_cells_count += 1
                    except (json.JSONDecodeError, AttributeError, TypeError):
                        continue

                if valid_cells_count > 0:
                    row_data["average_response_time"] = round(
                        total_response_time / valid_cells_count, 2
                    )

                # Eval columns on the snapshot dataset (base-level evals)
                dataset_cols = snapshot_columns.filter(
                    source__in=[
                        SourceChoices.EVALUATION.value,
                        SourceChoices.EVALUATION_TAGS.value,
                    ],
                    source_id__in=[str(uuid.id) for uuid in eval_metric_ids],
                ).exclude(source_id__in=[str(id) for id in deleted_eval_metric_ids])
                for column in dataset_cols:
                    last_cell = column.cell_set.filter(
                        deleted=False, row__deleted=False, column__deleted=False
                    ).last()
                    status = last_cell.status if last_cell else "NotStarted"
                    name = column.name
                    name_present = any(col["name"] == name for col in column_config)

                    if not name_present:
                        col_entry = {
                            "status": (
                                status if isinstance(status, str) else str(status)
                            ),
                            "name": name,
                        }
                        em = eval_metric_map_stats.get(str(column.source_id))
                        if em:
                            col_entry["output_type"] = em.template.config.get(
                                "output", "score"
                            )
                            col_entry["eval_template_id"] = str(em.template.id)
                        column_config.append(col_entry)

                    try:
                        avg_score = calculate_column_average(column.id)
                        averages[str(row_data["dataset_id"])][name] = {
                            **avg_score,
                            "column": column,
                        }
                        if isinstance(avg_score, dict):
                            row_data[name] = avg_score.get("average", 0)
                        else:
                            row_data[name] = (
                                float(avg_score) if avg_score is not None else 0
                            )
                    except (TypeError, ValueError):
                        row_data[name] = 0

                table_data.append(row_data)

            # ── Process each experiment dataset (FK relation) ────────
            for exp_dataset in experiment.experiment_datasets.filter(
                deleted=False
            ).all():
                columns = exp_dataset.columns.filter(deleted=False)

                row_data = {
                    "dataset_id": str(exp_dataset.id),
                    "experiment_dataset_name": exp_dataset.name,
                    "average_response_time": 0,
                    "prompt_token": 0,
                    "completion_token": 0,
                    "total_token": 0,
                }

                total_response_time = 0
                valid_cells_count = 0

                # Run prompt columns for token usage
                run_exp_columns = columns.filter(
                    source_id=str(exp_dataset.id), source=SourceChoices.EXPERIMENT.value
                )
                for column in run_exp_columns:
                    cells = column.cell_set.filter(
                        deleted=False, row__deleted=False, column__deleted=False
                    )

                    for cell in cells:
                        try:
                            value_infos = (
                                json.loads(cell.value_infos) if cell.value_infos else {}
                            )
                            metadata = (
                                value_infos.get("metadata", {})
                                if isinstance(value_infos.get("metadata"), dict)
                                else json.loads(value_infos.get("metadata", "{}"))
                            )
                            usage = metadata.get("usage", {})

                            if usage:
                                row_data["prompt_token"] += (
                                    usage.get("prompt_tokens") or 0
                                )
                                row_data["completion_token"] += (
                                    usage.get("completion_tokens") or 0
                                )
                                row_data["total_token"] += (
                                    usage.get("total_tokens") or 0
                                )

                                response_time = metadata.get("response_time")
                                if response_time is not None:
                                    total_response_time += response_time
                                    valid_cells_count += 1
                        except (json.JSONDecodeError, AttributeError, TypeError):
                            continue

                if valid_cells_count > 0:
                    row_data["average_response_time"] = round(
                        total_response_time / valid_cells_count, 2
                    )

                # Evaluation columns (exclude reason columns)
                eval_columns = columns.filter(
                    source__in=[
                        SourceChoices.EXPERIMENT_EVALUATION.value,
                        SourceChoices.EXPERIMENT_EVALUATION_TAGS.value,
                    ],
                    source_id__startswith=str(exp_dataset.id),
                ).exclude(name__endswith="-reason")
                for column in eval_columns:
                    # Skip deleted/hidden evaluations
                    if column.source in [
                        SourceChoices.EXPERIMENT_EVALUATION.value,
                        SourceChoices.EXPERIMENT_EVALUATION_TAGS.value,
                    ]:
                        eval_id_from_source = None
                        if column.source_id and "-sourceid-" in column.source_id:
                            eval_id_from_source = column.source_id.split("-sourceid-")[
                                1
                            ]

                        if eval_id_from_source and eval_id_from_source in [
                            str(id) for id in deleted_eval_metric_ids
                        ]:
                            continue

                    last_cell = column.cell_set.filter(
                        deleted=False, row__deleted=False, column__deleted=False
                    ).last()
                    status = last_cell.status if last_cell else "NotStarted"
                    name = column.name.split(f"-{exp_dataset.name}")[0]
                    name_present = any(
                        col["name"].split(f"-{exp_dataset.name}")[0] == name
                        for col in column_config
                    )

                    if not name_present:
                        reverse = False
                        eval_output_type = None
                        eval_tmpl_id = None
                        if column.source in [
                            SourceChoices.EXPERIMENT_EVALUATION.value,
                            SourceChoices.EVALUATION.value,
                        ]:
                            user_eval_id = (
                                column.source_id.split("-sourceid-")[1]
                                if column.source
                                == SourceChoices.EXPERIMENT_EVALUATION.value
                                else column.source_id
                            )
                            em = eval_metric_map_stats.get(str(user_eval_id))
                            if em:
                                from model_hub.services.experiment_defaults import (
                                    declared_higher_is_better,
                                )

                                declared = declared_higher_is_better(
                                    em.config, template=em.template
                                )
                                reverse = (
                                    not declared
                                    if type(declared) is bool
                                    else em.template.config.get("reverse_output", False)
                                )
                                eval_output_type = em.template.config.get(
                                    "output", "score"
                                )
                                eval_tmpl_id = str(em.template.id)
                            else:
                                try:
                                    found_em = UserEvalMetric.objects.select_related(
                                        "template"
                                    ).get(id=user_eval_id)
                                    from model_hub.services.experiment_defaults import (
                                        declared_higher_is_better,
                                    )

                                    declared = declared_higher_is_better(
                                        found_em.config, template=found_em.template
                                    )
                                    reverse = (
                                        not declared
                                        if type(declared) is bool
                                        else found_em.template.config.get(
                                            "reverse_output", False
                                        )
                                    )
                                    eval_output_type = found_em.template.config.get(
                                        "output", "score"
                                    )
                                    eval_tmpl_id = str(found_em.template.id)
                                except UserEvalMetric.DoesNotExist:
                                    reverse = False
                        column_config.append(
                            {
                                "status": (
                                    status if isinstance(status, str) else str(status)
                                ),
                                "name": column.name.split(f"-{exp_dataset.name}")[0],
                                "reverse_output": reverse,
                                "output_type": eval_output_type,
                                "eval_template_id": eval_tmpl_id,
                            }
                        )

                    try:
                        avg_score = calculate_column_average(column.id)
                        averages[str(row_data["dataset_id"])][name] = {
                            **avg_score,
                            "column": column,
                        }
                        if isinstance(avg_score, dict):
                            row_data[name] = avg_score.get("average", 0)
                        else:
                            row_data[name] = (
                                float(avg_score) if avg_score is not None else 0
                            )
                    except (TypeError, ValueError):
                        row_data[name] = 0

                table_data.append(row_data)

            # Ranks
            isWinnerChosen = False
            if table_data:
                for row in table_data:
                    rank_id = (
                        row["dataset_id"]
                        if ExperimentComparison.objects.filter(
                            experiment_id=experiment_id,
                            experiment_dataset_id=row["dataset_id"],
                        ).exists()
                        else None
                    )
                    comparison = ExperimentComparison.objects.filter(
                        experiment_id=experiment_id,
                        experiment_dataset_id=rank_id,
                        deleted=False,
                    ).first()
                    row["rank"] = comparison.rank if comparison else None
                    if not isWinnerChosen:
                        isWinnerChosen = True if row["rank"] else False

            if getattr(request, "mcp_response", False):
                _explain_averages(table_data, column_config, averages, snapshot_dataset)

            return self._gm.success_response(
                {
                    "column_config": column_config,
                    "table_data": table_data,
                    "metadata": {"is_winner_chosen": isWinnerChosen},
                }
            )

        except ExperimentsTable.DoesNotExist:
            return self._gm.not_found(get_error_message("EXPERIMENT_NOT_FOUND"))
        except Exception as e:
            logger.exception(f"Error in fetching v2 experiment stats: {str(e)}")
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_GET_EXP_DATA")
            )


class ExperimentEvaluationStatsView(APIView):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    @swagger_auto_schema(
        responses={
            200: ExperimentEvaluationStatsResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        }
    )
    def get(self, request, experiment_id, evaluation_id):
        try:
            organization = _request_organization(request)
            experiment = (
                _scoped_experiment_queryset(request, organization)
                .prefetch_related(
                    "experiments_datasets__columns",
                    "experiment_datasets__columns",
                    "user_eval_template_ids",
                )
                .select_related("dataset")
                .get(id=experiment_id)
            )
            evaluation_model = experiment.user_eval_template_ids.select_related(
                "template"
            ).get(
                id=evaluation_id,
                organization=organization,
                deleted=False,
            )

            # Get all experiment datasets and their columns
            exp_datasets = (
                experiment.experiment_datasets.prefetch_related("columns").filter(
                    deleted=False
                )
                if experiment.snapshot_dataset_id
                else experiment.experiments_datasets.prefetch_related("columns").filter(
                    deleted=False
                )
            )
            if not exp_datasets:
                return self._gm.bad_request(
                    get_error_message("EXPERIMENT_DATASET_NOT_FOUND")
                )

            response_data = {
                "experiment_id": str(experiment_id),
                "experiment_name": experiment.name,
                "evaluation_id": str(evaluation_id),
                "evaluation_name": str(evaluation_model.name),
                "evaluation_template_id": str(evaluation_model.template.id),
                "dataset_id": str(experiment.dataset.id),
                "dataset_name": experiment.dataset.name,
                "evaluation_columns": [],
            }

            # Process evaluation columns from all experiment datasets
            evaluation_id_str = str(evaluation_model.id)
            eval_columns = []
            for exp_dataset in exp_datasets:
                dataset_eval_columns = exp_dataset.columns.filter(
                    source__in=[
                        SourceChoices.EXPERIMENT_EVALUATION.value,
                        SourceChoices.EXPERIMENT_EVALUATION_TAGS.value,
                    ]
                ).filter(
                    Q(source_id=evaluation_id_str)
                    | Q(source_id__endswith=f"-sourceid-{evaluation_id_str}")
                )
                eval_columns.extend(dataset_eval_columns)

            for column in eval_columns:
                cells = column.cell_set.filter(
                    deleted=False, row__deleted=False, column__deleted=False
                )

                # Calculate token statistics
                total_completion_tokens = 0
                total_prompt_tokens = 0
                total_tokens = 0
                total_response_time = 0
                valid_cells = 0

                for cell in cells:
                    try:
                        value_infos = (
                            json.loads(cell.value_infos) if cell.value_infos else {}
                        )
                        metadata = value_infos.get("metadata", {})
                        usage = metadata.get("usage", {})

                        if usage:
                            total_completion_tokens += (
                                usage.get("completion_tokens") or 0
                            )
                            total_prompt_tokens += usage.get("prompt_tokens") or 0
                            total_tokens += usage.get("total_tokens") or 0
                            total_response_time += metadata.get("response_time") or 0
                            valid_cells += 1
                    except (json.JSONDecodeError, AttributeError, TypeError):
                        continue

                eval_stats = {
                    "column_name": column.name,
                    "column_id": str(column.id),
                    "total_rows": cells.count(),
                    "success_rate": (
                        (
                            cells.exclude(status=CellStatus.ERROR.value).count()
                            / cells.count()
                            * 100
                        )
                        if cells.count() > 0
                        else 0
                    ),
                    "avg_response_time": (
                        round(total_response_time / valid_cells, 2)
                        if valid_cells > 0
                        else 0
                    ),
                    "token_usage": {
                        "avg_completion_tokens": (
                            round(total_completion_tokens / valid_cells, 2)
                            if valid_cells > 0
                            else 0
                        ),
                        "avg_prompt_tokens": (
                            round(total_prompt_tokens / valid_cells, 2)
                            if valid_cells > 0
                            else 0
                        ),
                        "avg_total_tokens": (
                            round(total_tokens / valid_cells, 2)
                            if valid_cells > 0
                            else 0
                        ),
                        "total_tokens": total_tokens,
                    },
                }

                # Add score statistics if available
                try:
                    eval_stats["avg_score"] = calculate_column_average(column.id)
                except Exception:
                    eval_stats["avg_score"] = None

                response_data["evaluation_columns"].append(eval_stats)

            return self._gm.success_response(response_data)

        except (ExperimentsTable.DoesNotExist, UserEvalMetric.DoesNotExist):
            return self._gm.not_found(get_error_message("EXPERIMENT_NOT_FOUND"))
        except Exception as e:
            logger.exception(f"Error in fetching experiment's details: {str(e)}")
            return self._gm.bad_request(get_error_message("FAILED_TO_GET_EXP_DATA"))


class ExperimentDatasetComparisonView(APIView):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    def _calculate_column_metrics(self, column, exp_dataset):
        """Calculate metrics for a single column"""
        cells = column.cell_set.filter(
            deleted=False, row__deleted=False, column__deleted=False
        )
        total_completion_tokens, total_tokens, total_response_time, valid_cells = (
            0,
            0,
            0,
            0,
        )

        for cell in cells:
            try:
                value_infos = json.loads(cell.value_infos) if cell.value_infos else {}
                metadata = (
                    value_infos.get("metadata", {})
                    if isinstance(value_infos.get("metadata"), dict)
                    else json.loads(value_infos.get("metadata", "{}"))
                )
                usage = metadata.get("usage", {})
                if usage:
                    total_completion_tokens += usage.get("completion_tokens") or 0
                    total_tokens += usage.get("total_tokens") or 0
                    total_response_time += metadata.get("response_time") or 0
                    valid_cells += 1
            except (json.JSONDecodeError, AttributeError, TypeError):
                continue

        avg_score = None
        try:
            avg_score = calculate_column_average(column.id)
        except Exception:
            pass

        if valid_cells == 0:
            return {
                "column_id": str(column.id),
                "column_name": column.name,
                "avg_completion_tokens": 0,
                "avg_total_tokens": 0,
                "avg_response_time": 0,
                "avg_score": avg_score,
            }

        return {
            "column_id": str(column.id),
            "column_name": column.name,
            "avg_completion_tokens": round(total_completion_tokens / valid_cells, 2),
            "avg_total_tokens": round(total_tokens / valid_cells, 2),
            "avg_response_time": round(total_response_time / valid_cells, 2),
            "avg_score": avg_score,
        }

    def _calculate_dataset_metrics(self, exp_dataset):
        """Calculate metrics for a dataset"""

        columns = exp_dataset.columns.all()
        column_metrics = [
            metrics
            for column in columns
            if (metrics := self._calculate_column_metrics(column, exp_dataset))
        ]

        weighted_score_sum = 0.0
        total_weight = 0.0
        for m in column_metrics:
            if m["avg_score"] and m["avg_score"].get("average") is not None:
                col_key = m["column_name"].split(f"-{exp_dataset.name}")[0]
                weight = self.weights.get(col_key, 0)
                if weight > 0:
                    weighted_score_sum += m["avg_score"]["average"] * weight
                    total_weight += weight
        weighted_avg_score = (
            weighted_score_sum / total_weight if total_weight > 0 else None
        )
        try:
            return {
                "dataset_id": str(exp_dataset.id),
                "avg_completion_tokens": sum(
                    m["avg_completion_tokens"] for m in column_metrics
                )
                / len(column_metrics),
                "avg_total_tokens": sum(m["avg_total_tokens"] for m in column_metrics)
                / len(column_metrics),
                "avg_response_time": sum(m["avg_response_time"] for m in column_metrics)
                / len(column_metrics),
                "avg_score": weighted_avg_score,
                "columns": column_metrics,
            }
        except Exception:
            return {
                "dataset_id": str(exp_dataset.id),
                "avg_completion_tokens": 0,
                "avg_total_tokens": 0,
                "avg_response_time": 0,
                "avg_score": weighted_avg_score,
                "columns": column_metrics,
            }

    def _calculate_for_base_column(self, base_dataset, base_column, eval_metric_ids):
        column_metrics = self._calculate_column_metrics(base_column, base_dataset)
        dataset_cols = Column.objects.filter(
            dataset=base_dataset,
            deleted=False,
            source__in=[
                SourceChoices.EVALUATION.value,
                SourceChoices.EVALUATION_TAGS.value,
            ],
            source_id__in=[str(uuid.id) for uuid in eval_metric_ids],
        )

        eval_column_metrics = [
            metrics
            for column in dataset_cols
            if (metrics := self._calculate_column_metrics(column, base_dataset))
        ]
        weighted_score_sum = 0.0
        total_weight = 0.0
        for m in eval_column_metrics:
            if m["avg_score"] and m["avg_score"].get("average") is not None:
                col_key = m["column_name"].split(f"-{base_dataset.name}")[0]
                weight = self.weights.get(col_key, 0)
                if weight > 0:
                    weighted_score_sum += m["avg_score"]["average"] * weight
                    total_weight += weight
        weighted_avg_score = (
            weighted_score_sum / total_weight if total_weight > 0 else None
        )

        # column_metrics already averaged over valid_cells; do not divide a
        # second time by len(cells) (DSX P1-3).
        return {
            "dataset_id": str(base_dataset.id),
            "avg_completion_tokens": column_metrics["avg_completion_tokens"],
            "avg_total_tokens": column_metrics["avg_total_tokens"],
            "avg_response_time": column_metrics["avg_response_time"],
            "avg_score": weighted_avg_score,
            "columns": eval_column_metrics,
        }

    @validated_request(
        request_serializer=ExperimentComparisonWeightsRequestSerializer,
        responses={
            200: ExperimentDatasetComparisonResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    def post(self, request, experiment_id):
        try:
            # Get evaluation-specific weights.
            self.weights = _normalize_experiment_comparison_weights(
                request.validated_data.get("weights", {})
            )

            organization = _request_organization(request)
            experiment = (
                _scoped_experiment_queryset(request, organization)
                .prefetch_related(
                    "dataset",
                    "experiments_datasets",
                    "experiments_datasets__columns",
                    "user_eval_template_ids",
                )
                .get(id=experiment_id)
            )

            dataset_metrics = [
                metrics
                for exp_dataset in experiment.experiments_datasets.all()
                if (metrics := self._calculate_dataset_metrics(exp_dataset))
            ]

            if experiment.column:
                base_result = self._calculate_for_base_column(
                    experiment.dataset,
                    experiment.column,
                    experiment.user_eval_template_ids.all(),
                )
                if base_result:
                    dataset_metrics.append(base_result)

            if not dataset_metrics:
                return self._gm.success_response(
                    {
                        "experiment_id": str(experiment_id),
                        "experiment_name": experiment.name,
                        "total_datasets": 0,
                        "dataset_comparisons": [],
                    }
                )

            rank_and_persist_comparisons(
                experiment_id,
                dataset_metrics,
                self.weights,
                persist=_can_persist_experiment_comparison(request, experiment),
            )

            return self._gm.success_response(
                {
                    "experiment_id": str(experiment_id),
                    "experiment_name": experiment.name,
                    "total_datasets": len(dataset_metrics),
                    "weights_applied": self.weights,  # Include weights in response
                    "dataset_comparisons": dataset_metrics,
                }
            )

        except ExperimentsTable.DoesNotExist:
            return self._gm.bad_request(get_error_message("EXPERIMENT_NOT_FOUND"))
        except Exception as e:
            logger.exception(f"Error in comparing experiment: {str(e)}")
            return self._gm.bad_request(get_error_message("FAILED_TO_COMPARE_EXPS"))


class ExperimentDatasetComparisonV2View(APIView):
    """V2 compare view: reads from experiment_datasets FK + snapshot_dataset."""

    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    def _calculate_column_metrics(self, column):
        cells = column.cell_set.filter(
            deleted=False, row__deleted=False, column__deleted=False
        )
        total_completion_tokens, total_tokens, total_response_time, valid_cells = (
            0,
            0,
            0,
            0,
        )

        for cell in cells:
            try:
                value_infos = json.loads(cell.value_infos) if cell.value_infos else {}
                metadata = (
                    value_infos.get("metadata", {})
                    if isinstance(value_infos.get("metadata"), dict)
                    else json.loads(value_infos.get("metadata", "{}"))
                )
                usage = metadata.get("usage", {})
                if usage:
                    total_completion_tokens += usage.get("completion_tokens") or 0
                    total_tokens += usage.get("total_tokens") or 0
                    total_response_time += metadata.get("response_time") or 0
                    valid_cells += 1
            except (json.JSONDecodeError, AttributeError, TypeError):
                continue

        avg_score = None
        try:
            avg_score = calculate_column_average(column.id)
        except Exception:
            pass

        return {
            "column_id": str(column.id),
            "column_name": column.name,
            "avg_completion_tokens": (
                round(total_completion_tokens / valid_cells, 2) if valid_cells else 0
            ),
            "avg_total_tokens": (
                round(total_tokens / valid_cells, 2) if valid_cells else 0
            ),
            "avg_response_time": (
                round(total_response_time / valid_cells, 2) if valid_cells else 0
            ),
            "avg_score": avg_score,
        }

    def _calculate_dataset_metrics(
        self, exp_dataset, eval_metric_ids, deleted_eval_metric_ids
    ):
        columns = exp_dataset.columns.filter(deleted=False)

        # Run-prompt / agent output columns for token usage
        run_exp_columns = columns.filter(
            source_id=str(exp_dataset.id),
            source=SourceChoices.EXPERIMENT.value,
        )
        total_completion_tokens, total_tokens, total_response_time, valid_cells = (
            0,
            0,
            0,
            0,
        )
        for column in run_exp_columns:
            metrics = self._calculate_column_metrics(column)
            total_completion_tokens += metrics["avg_completion_tokens"]
            total_tokens += metrics["avg_total_tokens"]
            total_response_time += metrics["avg_response_time"]
            if metrics["avg_completion_tokens"] or metrics["avg_response_time"]:
                valid_cells += 1

        # Eval columns (exclude reason columns)
        eval_columns = (
            columns.filter(
                source__in=[
                    SourceChoices.EXPERIMENT_EVALUATION.value,
                    SourceChoices.EXPERIMENT_EVALUATION_TAGS.value,
                ],
                source_id__startswith=str(exp_dataset.id),
            )
            .exclude(name__endswith="-reason")
            .exclude(source_id__in=[str(eid) for eid in deleted_eval_metric_ids])
        )

        eval_column_metrics = [
            self._calculate_column_metrics(col) for col in eval_columns
        ]

        weighted_score_sum = 0.0
        total_weight = 0.0
        for m in eval_column_metrics:
            if m["avg_score"] and m["avg_score"].get("average") is not None:
                col_key = m["column_name"].split(f"-{exp_dataset.name}")[0]
                weight = self.weights.get(col_key, 0)
                if weight > 0:
                    weighted_score_sum += m["avg_score"]["average"] * weight
                    total_weight += weight

        avg_completion = total_completion_tokens / valid_cells if valid_cells else 0
        avg_tokens = total_tokens / valid_cells if valid_cells else 0
        avg_response = total_response_time / valid_cells if valid_cells else 0

        return {
            "dataset_id": str(exp_dataset.id),
            "avg_completion_tokens": round(avg_completion, 2),
            "avg_total_tokens": round(avg_tokens, 2),
            "avg_response_time": round(avg_response, 2),
            "avg_score": (
                weighted_score_sum / total_weight if total_weight > 0 else None
            ),
            "columns": eval_column_metrics,
        }

    def _calculate_base_metrics(
        self, snapshot_dataset, base_column, eval_metric_ids, deleted_eval_metric_ids
    ):
        column_metrics = self._calculate_column_metrics(base_column)

        dataset_cols = (
            Column.objects.filter(
                dataset=snapshot_dataset,
                deleted=False,
                source__in=[
                    SourceChoices.EVALUATION.value,
                    SourceChoices.EVALUATION_TAGS.value,
                ],
                source_id__in=[str(m.id) for m in eval_metric_ids],
            )
            .exclude(source_id__in=[str(eid) for eid in deleted_eval_metric_ids])
            .exclude(name__endswith="-reason")
        )

        eval_column_metrics = [
            self._calculate_column_metrics(col) for col in dataset_cols
        ]

        weighted_score_sum = 0.0
        total_weight = 0.0
        for m in eval_column_metrics:
            if m["avg_score"] and m["avg_score"].get("average") is not None:
                col_key = m["column_name"].split(f"-{snapshot_dataset.name}")[0]
                weight = self.weights.get(col_key, 0)
                if weight > 0:
                    weighted_score_sum += m["avg_score"]["average"] * weight
                    total_weight += weight

        return {
            "dataset_id": str(snapshot_dataset.id),
            "avg_completion_tokens": column_metrics["avg_completion_tokens"],
            "avg_total_tokens": column_metrics["avg_total_tokens"],
            "avg_response_time": column_metrics["avg_response_time"],
            "avg_score": (
                weighted_score_sum / total_weight if total_weight > 0 else None
            ),
            "columns": eval_column_metrics,
        }

    @validated_request(
        request_serializer=ExperimentComparisonWeightsRequestSerializer,
        responses={
            200: ExperimentDatasetComparisonResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    def post(self, request, experiment_id):
        try:
            self.weights = _normalize_experiment_comparison_weights(
                request.validated_data.get("weights", {})
            )

            organization = _request_organization(request)
            experiment = (
                _scoped_experiment_queryset(request, organization)
                .prefetch_related(
                    "experiment_datasets",
                    "experiment_datasets__columns",
                    "user_eval_template_ids",
                    "snapshot_dataset",
                )
                .get(id=experiment_id)
            )

            if not experiment.snapshot_dataset_id:
                return self._gm.bad_request(
                    "This experiment has no snapshot dataset. "
                    "Use the v1 compare endpoint."
                )

            snapshot_dataset = experiment.snapshot_dataset
            eval_metric_ids = (
                experiment.user_eval_template_ids.filter(template__deleted=False)
                .select_related("template")
                .all()
            )
            deleted_eval_metric_ids = list(
                experiment.user_eval_template_ids.filter(
                    template__deleted=True
                ).values_list("id", flat=True)
            )

            dataset_metrics = []

            # Process each EDT (prompt config / agent config)
            for exp_dataset in experiment.experiment_datasets.filter(deleted=False):
                metrics = self._calculate_dataset_metrics(
                    exp_dataset, eval_metric_ids, deleted_eval_metric_ids
                )
                if metrics:
                    dataset_metrics.append(metrics)

            # Process base column (if present)
            if experiment.column:
                snapshot_col = _experiment_snapshot_reference_column(
                    experiment,
                    Column.objects.filter(dataset=snapshot_dataset, deleted=False),
                )
                if snapshot_col:
                    base_result = self._calculate_base_metrics(
                        snapshot_dataset,
                        snapshot_col,
                        eval_metric_ids,
                        deleted_eval_metric_ids,
                    )
                    if base_result:
                        dataset_metrics.append(base_result)

            if not dataset_metrics:
                return self._gm.success_response(
                    {
                        "experiment_id": str(experiment_id),
                        "experiment_name": experiment.name,
                        "total_datasets": 0,
                        "dataset_comparisons": [],
                    }
                )

            rank_and_persist_comparisons(
                experiment_id,
                dataset_metrics,
                self.weights,
                persist=_can_persist_experiment_comparison(request, experiment),
            )

            return self._gm.success_response(
                {
                    "experiment_id": str(experiment_id),
                    "experiment_name": experiment.name,
                    "total_datasets": len(dataset_metrics),
                    "weights_applied": self.weights,
                    "dataset_comparisons": dataset_metrics,
                }
            )

        except ExperimentsTable.DoesNotExist:
            return self._gm.bad_request(get_error_message("EXPERIMENT_NOT_FOUND"))
        except Exception as e:
            logger.exception(f"Error in comparing v2 experiment: {str(e)}")
            return self._gm.bad_request(get_error_message("FAILED_TO_COMPARE_EXPS"))


class RunAdditionalEvaluationsView(APIView):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    @validated_request(
        request_serializer=ExperimentAdditionalEvaluationsRequestSerializer,
        responses={
            200: ExperimentMessageResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    def post(self, request, experiment_id):
        """
        Request body format:
        {
            "eval_template_ids": ["uuid1", "uuid2", ...]
        }
        """
        try:
            organization = _request_organization(request)
            experiment = (
                _scoped_experiment_queryset(request, organization)
                .select_related("dataset")
                .prefetch_related("experiments_datasets", "user_eval_template_ids")
                .filter(id=experiment_id)
                .first()
            )
            if not experiment:
                return self._gm.not_found("Experiment not found")

            eval_template_ids = [
                str(eval_id) for eval_id in request.validated_data["eval_template_ids"]
            ]
            # An experiment with a snapshot keeps its evaluations on the
            # snapshot (Add evaluation, evaluation groups, create).
            scoped_metrics = UserEvalMetric.objects.filter(
                _request_workspace_filter(request, "workspace"),
                id__in=eval_template_ids,
                dataset_id__in=[
                    dataset_id
                    for dataset_id in (
                        experiment.dataset_id,
                        experiment.snapshot_dataset_id,
                    )
                    if dataset_id
                ],
                organization=organization,
                deleted=False,
            ).filter(
                Q(source_id__in=["", str(experiment.id)]) | Q(source_id__isnull=True)
            )
            # External metrics (SRV-5) are scored by the caller: refuse them
            # before any write (source_id, columns, status, workflow).
            refusal = external_execution_refusal(
                eval_template_ids, queryset=scoped_metrics
            )
            if refusal:
                return self._gm.bad_request(refusal)
            metrics = exclude_external(scoped_metrics)
            metric_instances = list(metrics)
            found_metric_ids = {str(metric.id) for metric in metric_instances}
            missing_metric_ids = set(eval_template_ids) - found_metric_ids
            if missing_metric_ids:
                return self._gm.bad_request(
                    f"Eval metric IDs not found for this experiment: {missing_metric_ids}"
                )
            # Starting a run would stop the one that is going, so evaluations
            # kept on the experiment's snapshot wait until it finishes.
            if experiment.status in (
                StatusType.RUNNING.value,
                StatusType.QUEUED.value,
            ) and any(
                str(metric.dataset_id) == str(experiment.snapshot_dataset_id)
                for metric in metric_instances
            ):
                return self._gm.bad_request(
                    "A run of this experiment is going. "
                    "Run these evaluations when it finishes."
                )
            recorded_run = records_runs(experiment)
            if recorded_run:
                refused = _recorded_scoring_refusal(request, experiment)
                if refused is not None:
                    return refused

            metrics.update(source_id=str(experiment.id))
            if recorded_run:
                # The page of such an experiment shows recorded runs: score as
                # Run evaluations does, which records the scores as a run. That
                # empties the cells once it is accepted: refused, the earlier
                # scores stay.
                experiment.user_eval_template_ids.add(*metric_instances)
                _build_and_save_v2_column_order(experiment, experiment.snapshot_dataset)
                refused = _score_in_recorded_run(request, experiment, eval_template_ids)
                if refused is not None:
                    return refused
                return self._gm.success_response(
                    {"message": "Additional evaluations added successfully"}
                )

            experiment_runner = ExperimentRunner(experiment_id=experiment.id)
            experiment_runner.load_experiment()
            logger.info("SENDING FOR EMPTY")
            experiment_runner.empty_or_create_evals_column(
                eval_template_ids=eval_template_ids
            )
            logger.info("EMPTIED")
            experiment.user_eval_template_ids.add(*metric_instances)
            experiment.user_eval_template_ids.all().filter(
                id__in=eval_template_ids
            ).update(status=StatusType.EXPERIMENT_EVALUATION.value)
            # Runs that already finished list these evaluations before they score.
            from model_hub.services.experiment_additional_eval_catalog import (
                append_metric_to_recorded_runs,
            )

            with transaction.atomic():
                for metric in metric_instances:
                    append_metric_to_recorded_runs(experiment, metric)

            # Start V2 Temporal workflow to actually execute the evals. An
            # experiment from before snapshots has no such run: the evaluation
            # sweeper (tasks/user_evaluation.py, execute_evaluation) scores its
            # evaluations, as it does an evaluation group's.
            try:
                from tfc.temporal.experiments import start_experiment_v2_workflow

                start_experiment_v2_workflow(
                    experiment_id=str(experiment.id),
                    rerun_eval_template_ids=eval_template_ids,
                )
            except Exception as wf_err:
                logger.warning(
                    "Failed to start eval workflow for run-evaluations",
                    experiment_id=str(experiment.id),
                    error=str(wf_err),
                )

            return self._gm.success_response(
                {"message": "Additional evaluations added successfully"}
            )

        except ValueError:
            return self._gm.bad_request(
                get_error_message("FAILED_TO_ADD_ADDITIONAL_EVAL")
            )
        except Exception as e:
            logger.exception(f"Error in adding additional eval: {str(e)}")
            return self._gm.bad_request(
                get_error_message("FAILED_TO_ADD_ADDITIONAL_EVAL")
            )


def _add_evaluation_columns(experiment, metric):
    """Create the result (and reason) columns of an added evaluation.

    As the dataset grid does, the original results view shows them at once
    instead of waiting for a rerun to rebuild the column order.
    """
    runner = ExperimentRunner(experiment_id=experiment.id)
    runner.load_experiment()
    runner.empty_or_create_evals_column(eval_template_ids=[str(metric.id)])
    experiment.user_eval_template_ids.filter(id=metric.id).update(
        status=StatusType.EXPERIMENT_EVALUATION.value
    )
    if experiment.snapshot_dataset_id:
        _build_and_save_v2_column_order(experiment, experiment.snapshot_dataset)


def _recorded_scoring_refusal(request, experiment):
    """Every refusal of a recorded scoring that is known before anything is saved."""
    from model_hub.services.experiment_submit import run_is_going

    # A going run scores with the evaluations as they were when it started.
    if run_is_going(experiment):
        return GeneralMethods().bad_request(EXPERIMENT_STILL_RUNNING)
    workspace = request_workspace(request)
    if workspace is None or not request.user.can_write_to_workspace(workspace):
        return GeneralMethods().forbidden_response(
            "Workspace write permission is required."
        )
    return None


def _score_in_recorded_run(request, experiment, metric_ids):
    """Score evaluations saved on an experiment that records its runs.

    The same request as Run evaluations. Returns None, or its refusal: then
    nothing is left waiting, or the evaluation sweeper would score it, and charge
    for it, after the person was told that it did not run.
    """
    metrics = UserEvalMetric.objects.filter(id__in=metric_ids)
    # What an evaluation that has run before goes back to when it is refused.
    settled = dict(
        metrics.filter(
            status__in=[
                StatusType.COMPLETED.value,
                StatusType.PARTIAL_COMPLETED.value,
                StatusType.FAILED.value,
                StatusType.ERROR.value,
                StatusType.CANCELLED.value,
            ]
        ).values_list("id", "status")
    )
    metrics.update(status=StatusType.RUNNING.value)
    request._full_data = {"user_eval_metric_ids": metric_ids, "failed_only": False}
    response = ExperimentRerunCellsV2View().post(request, experiment_id=experiment.id)
    if response.status_code < 300:
        return None
    if response.status_code != 503:  # 503: the run is saved, a retry starts it.
        waiting = Q()
        for metric_id in metric_ids:
            waiting |= Q(source_id=metric_id) | Q(
                source_id__endswith=f"-sourceid-{metric_id}"
            )
        columns = Column.objects.filter(
            waiting, dataset_id=experiment.snapshot_dataset_id, deleted=False
        )
        _release_unstarted_eval_rerun(
            experiment,
            experiment.status,
            experiment.snapshot_dataset_id,
            list(columns.values_list("id", flat=True)),
            metric_ids,
        )
        metrics.update(status=StatusType.INACTIVE.value)
        for metric_id, metric_status in settled.items():
            UserEvalMetric.objects.filter(id=metric_id).update(status=metric_status)
    return response


class AddExperimentEvalView(APIView):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    @validated_request(
        request_serializer=UserEvalMutationRequestSerializer,
        responses={
            200: ExperimentAddEvalResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    def post(self, request, experiment_id, *args, **kwargs):
        try:
            organization = _request_organization(request)
            validated_data = request.validated_data
            save_as_template = validated_data.get("save_as_template", False)
            run = validated_data.get("run", False)
            try:
                experiment = (
                    _scoped_experiment_queryset(request, organization)
                    .select_related("dataset")
                    .get(
                        id=experiment_id,
                        dataset__organization=organization,
                        deleted=False,
                    )
                )
            except ExperimentsTable.DoesNotExist:
                return self._gm.not_found("Experiment not found")

            # Templates are resolved among the system templates and this
            # organization's templates in the request's workspace.
            accessible_templates = _accessible_eval_templates(
                organization, caller_workspace(request)
            )
            template_id = validated_data.get("template_id")
            if _usable_external_template(
                organization, caller_workspace(request), template_id
            ):
                return self._gm.bad_request(EXTERNAL_TEMPLATE_REFUSAL)
            template = _scoped_eval_template(organization, template_id, request=request)
            if template is None:
                return self._gm.not_found("Eval template not found")
            workspace = request_workspace(request)
            try:
                _require_knowledge_base(
                    validated_data.get("kb_id"),
                    organization,
                    caller_workspace(request),
                )
                selected_template, pin = resolve_eval_entries(
                    [validated_data],
                    organization,
                    accessible_templates=accessible_templates,
                )[0]
                pin = None if pin is PIN_UNSET else pin
                from model_hub.utils.composite_weight_checks import (
                    check_binding_weights,
                )

                check_binding_weights(validated_data, selected_template, version=pin)
                if save_as_template and pin is not None:
                    return self._gm.bad_request(
                        "Save a new template separately before selecting its version"
                    )
                definition = selected_template
                if pin is not None:
                    definition = copy.copy(selected_template)
                    definition.config = {
                        **(selected_template.config or {}),
                        **(pin.config_snapshot or {}),
                    }
            except ValueError as e:
                return self._gm.bad_request(str(e))
            score_after_run = False
            http_run = run and bool(http_source_ids(experiment))
            # An experiment with recorded runs shows those: scoring its stored
            # outputs is recorded as Run evaluations records it. When a run of
            # a non-HTTP experiment is already going, save the new evaluation
            # now and queue its scoring to start after that run finishes.
            recorded_run = run and (http_run or records_runs(experiment))
            if recorded_run:
                from model_hub.services.experiment_submit import (
                    run_is_going,
                    validate_execution_key,
                )

                execution_key = validate_execution_key(
                    request.headers.get("Idempotency-Key")
                )
                if workspace is None or not request.user.can_write_to_workspace(
                    workspace
                ):
                    return self._gm.forbidden_response(
                        "Workspace write permission is required."
                    )
                if run_is_going(experiment):
                    if (
                        http_run
                        or execution_key is not None
                        or not experiment.snapshot_dataset_id
                        or experiment.status == StatusType.CANCELLED.value
                    ):
                        return self._gm.bad_request(EXPERIMENT_STILL_RUNNING)
                    recorded_run = False
                    score_after_run = True
            elif run and experiment.snapshot_dataset_id:
                # Running the evaluation restarts the experiment's workflow,
                # which would stop the run that is going: it is saved now and
                # scored when that run has ended. After a Stop whose runs have
                # not ended yet nothing waits: refuse before any write.
                from model_hub.services.experiment_submit import run_is_going

                score_after_run = run_is_going(experiment)
                if score_after_run and experiment.status == StatusType.CANCELLED.value:
                    return self._gm.bad_request(EXPERIMENT_STILL_RUNNING)
            # Save as template if requested
            if UserEvalMetric.objects.filter(
                name=validated_data.get("name"),
                organization=organization,
                dataset_id=experiment.dataset.id,
                deleted=False,
            ).exists():
                return self._gm.bad_request(get_error_message("EVAL_NAME_EXISTS"))

            # V2 experiments use snapshot_dataset for eval execution. Validate
            # mapped columns and required mapping keys before anything (including
            # a save-as-template copy) is written, so a rejected request leaves
            # no template behind to block a retry with the same name.
            eval_dataset = experiment.snapshot_dataset or experiment.dataset
            raw_config = validated_data.get("config") or {}
            raw_mapping = (
                raw_config.get("mapping") if isinstance(raw_config, dict) else None
            )
            logger.info("experiment_eval_config", config=raw_config)
            if experiment.snapshot_dataset_id and isinstance(raw_mapping, dict):
                raw_mapping = _translate_eval_mapping(
                    raw_mapping,
                    _build_column_mapping_from_snapshot(experiment.snapshot_dataset),
                )
                raw_config = {**raw_config, "mapping": raw_mapping}
            try:
                _validate_experiment_eval_mapping_columns(
                    raw_mapping,
                    eval_dataset,
                    is_snapshot=bool(experiment.snapshot_dataset_id),
                )
                normalized_config = normalize_eval_runtime_config(
                    definition.config, raw_config
                )
                _validate_eval_metric_mapping(definition, normalized_config)
                weights = entry_weight_overrides(validated_data, selected_template)
                normalized_config = with_weight_overrides(normalized_config, weights)
            except ValueError as e:
                return self._gm.bad_request(str(e))

            if save_as_template and (
                EvalTemplate.objects.filter(
                    name=validated_data.get("name"),
                    organization=organization,
                    deleted=False,
                ).exists()
                or EvalTemplate.no_workspace_objects.filter(
                    name=validated_data.get("name"),
                    owner=OwnerChoices.SYSTEM.value,
                    deleted=False,
                ).exists()
            ):
                return self._gm.bad_request(get_error_message("EVAL_NAME_EXISTS"))

            normalized_config = pinned_config(
                _with_default_reason_column(normalized_config), pin
            )
            if recorded_run and transaction.get_connection().settings_dict.get(
                "ATOMIC_REQUESTS"
            ):
                detail = "Experiment submission requires autocommit."
                return Response(
                    {
                        "status": False,
                        "type": "about:blank",
                        "code": "service_unavailable",
                        "detail": detail,
                        "message": detail,
                    },
                    status=503,
                )
            with transaction.atomic():
                if recorded_run:
                    _scoped_dataset_queryset(request, organization).select_for_update(
                        of=("self",)
                    ).get(pk=experiment.dataset_id)
                    experiment = (
                        _scoped_experiment_queryset(request, organization)
                        .select_for_update(of=("self",))
                        .get(pk=experiment.pk)
                    )
                if save_as_template:
                    new_config = copy.deepcopy(template.config or {})
                    input_config = normalized_config.get("config", {})
                    input_params = normalized_config.get("params", {})
                    for key in input_config:
                        if key in new_config.get("config", {}):
                            new_config["config"][key]["default"] = input_config[key]
                    if has_function_params_schema(new_config):
                        for key, value in input_params.items():
                            if key in new_config.get("function_params_schema", {}):
                                new_config["function_params_schema"][key]["default"] = (
                                    value
                                )
                    new_template = EvalTemplate.objects.create(
                        name=validated_data.get("name"),
                        description=template.description,
                        config=new_config,
                        eval_tags=template.eval_tags,
                        criteria=template.criteria,
                        choices=template.choices,
                        multi_choice=template.multi_choice,
                        organization=organization,
                        workspace=workspace,
                        owner=OwnerChoices.USER.value,
                        output_type_normalized=template.output_type_normalized,
                        choice_scores=template.choice_scores,
                        pass_threshold=template.pass_threshold,
                    )
                    audit_eval_template_change(
                        request,
                        new_template,
                        eval_template_audit.CREATED,
                        organization=organization,
                        route="experiment-save-as-template",
                        related_ids={
                            "source_template_id": template.id,
                            "experiment_id": experiment.id,
                        },
                    )
                    template_id = new_template.id
                    template = new_template

                user_eval_metric = UserEvalMetric.objects.create(
                    name=validated_data.get("name"),
                    organization=organization,
                    dataset_id=eval_dataset.id,
                    workspace=workspace,
                    kb_id=validated_data.get("kb_id"),
                    template_id=template_id,
                    pinned_version=pin,
                    config=normalized_config,
                    status=StatusType.EXPERIMENT_EVALUATION.value,
                    source_id=experiment.id,
                    user=request.user,
                    model=binding_model(
                        validated_data.get("model"), selected_template, pin
                    ),
                    error_localizer=validated_data.get("error_localizer", False),
                    composite_weight_overrides=(
                        None if weights is WEIGHTS_UNSET else weights
                    ),
                )

                experiment.user_eval_template_ids.add(user_eval_metric)
                if not (recorded_run or score_after_run):
                    # Keep an already recorded native run's evaluator census in
                    # sync with the experiment membership.  Results catalog
                    # ``metric_defs`` is derived from ``ExperimentRun`` pins, so a
                    # post-completion eval otherwise remains invisible there even
                    # though the classic Cell scorer writes its values.  One that
                    # is scored in a recorded run of its own is listed by that run.
                    from model_hub.services.experiment_additional_eval_catalog import (
                        append_metric_to_recorded_runs,
                    )

                    append_metric_to_recorded_runs(experiment, user_eval_metric)
                if recorded_run:
                    from model_hub.services.experiment_submit import (
                        stage_subset_submission,
                    )

                    if not http_run:
                        # The original results view shows the new column at once.
                        # Of an HTTP source the admitted worker alone prepares it.
                        _add_evaluation_columns(experiment, user_eval_metric)
                    request._full_data = {
                        "user_eval_metric_ids": [str(user_eval_metric.pk)],
                        "failed_only": False,
                    }
                    try:
                        staged = stage_subset_submission(
                            experiment,
                            request._full_data,
                            workspace,
                            request.headers.get("Idempotency-Key"),
                            actor=request.user,
                        )
                    except ValueError as refusal:
                        # Not scored, so not added either: nothing half done.
                        transaction.set_rollback(True)
                        return self._gm.bad_request(str(refusal))
                    if staged is None and http_run:
                        raise ValueError("Stored HTTP evaluation requires a snapshot")
                    # Its run is staged: the evaluation sweeper, which takes waiting
                    # evaluations, must not score it a second time.
                    UserEvalMetric.objects.filter(pk=user_eval_metric.pk).update(
                        status=StatusType.RUNNING.value
                    )
            if recorded_run:
                # Replay the staged intent; publication happens after commit. Work
                # that no recorded run can hold starts there on the classic path.
                response = ExperimentRerunCellsV2View().post(
                    request, experiment_id=experiment.pk
                )
                if response.status_code >= 300:
                    return response
                run = (
                    False  # The admitted native worker alone prepares evaluator cells.
                )
            if score_after_run:
                try:
                    queue_waiting_rerun(
                        experiment,
                        {"user_eval_metric_ids": [str(user_eval_metric.id)]},
                        workspace=workspace,
                        user=request.user,
                        new_metric_ids=[user_eval_metric.id],
                    )
                except Exception:
                    # The evaluation is saved; Run evaluations scores it.
                    logger.exception(
                        "waiting_rerun_not_started", experiment_id=str(experiment.id)
                    )
                    return self._gm.internal_server_error_response(
                        EVAL_RERUN_NOT_STARTED
                    )
            elif run:
                # An experiment from before snapshots has no run of its own:
                # the evaluation is prepared and left to the evaluation sweeper
                # (tasks/user_evaluation.py, execute_evaluation), as an
                # evaluation group's is, and the experiment is not set running.
                has_own_run = bool(experiment.snapshot_dataset_id)
                if has_own_run:
                    experiment.status = StatusType.RUNNING.value
                    experiment.save(update_fields=["status"])
                _add_evaluation_columns(experiment, user_eval_metric)
                if has_own_run:
                    # Start V2 Temporal workflow to actually execute the eval
                    try:
                        from tfc.temporal.experiments import (
                            start_experiment_v2_workflow,
                        )

                        start_experiment_v2_workflow(
                            experiment_id=str(experiment.id),
                            rerun_eval_template_ids=[str(user_eval_metric.id)],
                        )
                    except Exception as wf_err:
                        logger.warning(
                            "Failed to start eval workflow for add-eval",
                            experiment_id=str(experiment.id),
                            error=str(wf_err),
                        )
            elif not recorded_run:
                # Saved without running: the evaluation sweeper scores it, so its
                # columns are created now. A recorded run prepared its own above.
                _add_evaluation_columns(experiment, user_eval_metric)

            return self._gm.success_response(
                {
                    "message": "Evaluation added successfully",
                    "eval_id": str(user_eval_metric.id),
                }
            )

        except (Http404, _EvalTemplateOutOfScope) as e:
            return self._gm.not_found(str(e))
        except Exception as e:
            logger.exception(f"Error in adding additional eval: {str(e)}")
            return self._gm.bad_request(
                get_error_message("FAILED_TO_ADD_EVALUATION_IN_EXP")
            )


class ExperimentComparisonDetailsView(APIView):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    @swagger_auto_schema(
        responses={
            200: ExperimentComparisonDetailsResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        }
    )
    def get(self, request, experiment_id):
        try:
            organization = _request_organization(request)
            experiments = _scoped_experiment_queryset(request, organization)
            if not experiments.filter(id=experiment_id).exists():
                return self._gm.not_found("Experiment not found")

            # Get the latest comparison per dataset for this experiment
            latest_ids = (
                ExperimentComparison.objects.filter(
                    experiment_id=experiment_id, deleted=False
                )
                .values("experiment_dataset_id")
                .annotate(latest_id=Max("updated_at"))
                .values_list("latest_id", flat=True)
            )
            comparisons = ExperimentComparison.objects.filter(
                experiment_id=experiment_id,
                deleted=False,
                updated_at__in=latest_ids,
            ).order_by("rank")

            # Format the response data
            comparison_data = []
            for comparison in comparisons:
                data = {
                    "scores_weight": comparison.scores_weight,
                    "experiment_dataset_id": str(comparison.experiment_dataset_id),
                    "rank": comparison.rank,
                    "rank_suffix": get_rank_suffix(comparison.rank),
                    "metrics": {
                        "raw": {
                            "avg_completion_tokens": comparison.avg_completion_tokens,
                            "avg_total_tokens": comparison.avg_total_tokens,
                            "avg_response_time": comparison.avg_response_time,
                            "avg_score": comparison.avg_score,
                        },
                        "normalized": {
                            "completion_tokens": comparison.normalized_completion_tokens,
                            "total_tokens": comparison.normalized_total_tokens,
                            "response_time": comparison.normalized_response_time,
                            "score": comparison.normalized_score,
                        },
                    },
                    "weights": {
                        "response_time": comparison.response_time_weight,
                        "scores": comparison.scores_weight,
                        "total_tokens": comparison.total_tokens_weight,
                        "completion_tokens": comparison.completion_tokens_weight,
                    },
                    "overall_rating": comparison.overall_rating,
                }
                comparison_data.append(data)

            response_data = {
                "experiment_id": str(experiment_id),
                "total_comparisons": len(comparison_data),
                "comparisons": comparison_data,
            }

            return self._gm.success_response(response_data)

        except Exception as e:
            logger.exception(
                f"Error in fetching experiment's comparision data: {str(e)}"
            )
            return self._gm.bad_request(
                get_error_message("FAILED_TO_GET_EXP_COMPARE_DATA")
            )


class ExperimentDeleteView(APIView):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    def delete(self, request):
        try:
            # Get list of experiment IDs from request data
            experiment_ids = request.data.get("experiment_ids", [])

            if not experiment_ids:
                return self._gm.bad_request(get_error_message("MISSING_EXP_IDS"))

            # Bulk update experiments to mark them as deleted
            organization = _request_organization(request)
            experiments = _scoped_experiment_queryset(request, organization).filter(
                id__in=experiment_ids
            )
            if not experiments.exists():
                return self._gm.not_found("No experiments found")

            updated_count = bulk_soft_delete(experiments)

            return self._gm.success_response(
                {
                    "message": f"{updated_count} experiments deleted successfully",
                    "deleted_count": updated_count,
                }
            )

        except Exception as e:
            logger.exception(f"Error in deleting experiment: {str(e)}")
            return self._gm.bad_request(get_error_message("FAILED_TO_DELETE_EXP"))


class ExperimentRerunView(APIView):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    @validated_request(
        request_serializer=ExperimentRerunRequestSerializer,
        responses={
            200: ExperimentRerunStartResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    def post(self, request):
        try:
            data = request.validated_data
            experiment_ids = [
                str(experiment_id) for experiment_id in data["experiment_ids"]
            ]
            use_temporal = data.get("use_temporal", True)
            max_concurrent_rows = data.get("max_concurrent_rows", 10)
            organization = _request_organization(request)
            experiments = list(
                _scoped_experiment_queryset(request, organization).filter(
                    id__in=experiment_ids
                )
            )
            found_experiment_ids = {str(experiment.id) for experiment in experiments}
            missing_experiment_ids = set(experiment_ids) - found_experiment_ids
            if missing_experiment_ids:
                return self._gm.not_found("Experiment not found")
            experiment_ids = [str(experiment.id) for experiment in experiments]
            if any(http_source_ids(experiment) for experiment in experiments):
                return self._gm.bad_request(
                    "HTTP sources require the V2 whole-experiment rerun endpoint."
                )

            if use_temporal:
                # Use Temporal workflows
                from tfc.temporal.experiments import start_experiment_workflow

                # Set status to QUEUED immediately so UI reflects the change
                ExperimentsTable.objects.filter(id__in=experiment_ids).update(
                    status=StatusType.QUEUED.value
                )

                run_ids: list[str] = []
                for experiment_id in experiment_ids:
                    try:
                        workflow_id = start_experiment_workflow(
                            experiment_id=str(experiment_id),
                            max_concurrent_rows=max_concurrent_rows,
                        )
                        run_ids.append(
                            workflow_id
                            if isinstance(workflow_id, str) and workflow_id
                            else str(experiment_id)
                        )
                        logger.info(
                            f"Started Temporal workflow {workflow_id} for experiment {experiment_id}"
                        )
                    except Exception as e:
                        logger.exception(
                            f"Failed to start Temporal workflow for experiment {experiment_id}: {e}"
                        )
                        # Fall back to Celery for this experiment
                        ExperimentsTable.objects.filter(
                            id=experiment_id,
                            dataset__organization=organization,
                        ).filter(_request_workspace_filter(request)).update(
                            status=StatusType.RUNNING.value
                        )
                        process_experiments.apply_async(args=([str(experiment_id)],))
                        run_ids.append(str(experiment_id))

                return self._gm.success_response(
                    {
                        "experiment_id": experiment_ids[0] if experiment_ids else None,
                        "run_id": run_ids[0] if run_ids else None,
                        "experiment_ids": experiment_ids,
                        "run_ids": run_ids,
                        "status": StatusType.QUEUED.value,
                        "message": "Re-Run has started for the experiments.",
                    }
                )
            else:
                # Use Celery (legacy)
                ExperimentsTable.objects.filter(id__in=experiment_ids).update(
                    status=StatusType.RUNNING.value
                )
                process_experiments.apply_async(args=(experiment_ids,))
                return self._gm.success_response(
                    {
                        "experiment_id": experiment_ids[0] if experiment_ids else None,
                        "run_id": experiment_ids[0] if experiment_ids else None,
                        "experiment_ids": experiment_ids,
                        "run_ids": list(experiment_ids),
                        "status": StatusType.RUNNING.value,
                        "message": "Re-Run has started for the experiments.",
                    }
                )

        except Exception as e:
            logger.exception(f"Error in re run the experiment: {str(e)}")
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_RE_RUN_EXP")
            )


class DownloadExperimentsView(APIView):
    _gm = GeneralMethods()
    # A file response of the experiment's dataset cells and outputs.
    permission_classes = [IsAuthenticated, RefusesMcpKey]
    # parser_classes = (MultiPartParser, FormParser, JSONParser)

    @swagger_auto_schema(
        responses={
            200: openapi.Schema(
                type=openapi.TYPE_FILE,
                description="CSV file download.",
            ),
            **MODEL_HUB_ERROR_RESPONSES,
        }
    )
    def get(self, request, experiment_id, *args, **kwargs):
        try:
            # Only an experiment of the caller's organization and workspace
            # (through its dataset): the unscoped lookup let any signed-in
            # user download another organization's experiment as CSV. Another
            # organization's (or a deleted) experiment answers 404, as the
            # experiment's other reads do.
            try:
                experiment = (
                    _scoped_experiment_queryset(request)
                    .prefetch_related("user_eval_template_ids")
                    .filter(id=experiment_id)
                    .first()
                )
            except (DjangoValidationError, ValueError):
                return self._gm.not_found("Experiment not found")
            if experiment is None:
                return self._gm.not_found("Experiment not found")

            # Inputs and results must use the same captured row identities.
            export_dataset = experiment.snapshot_dataset or experiment.dataset

            ALLOWED_DATASET_COLUMN_SOURCES = [
                SourceChoices.OTHERS.value,
                SourceChoices.RUN_PROMPT.value,
            ]
            EVAL_COLUMN_SOURCES = {
                SourceChoices.EXPERIMENT_EVALUATION.value,
                SourceChoices.EVALUATION.value,
                SourceChoices.EVALUATION_REASON.value,
                SourceChoices.EXPERIMENT_EVALUATION_TAGS.value,
            }
            all_attached_metrics = list(
                experiment.user_eval_template_ids.select_related("template").all()
            )
            active_metric_ids = {
                str(metric.id)
                for metric in all_attached_metrics
                if not metric.deleted
                and (metric.template is None or not metric.template.deleted)
            }
            deleted_metric_ids = {
                str(metric.id)
                for metric in all_attached_metrics
                if metric.deleted
                or (metric.template is not None and metric.template.deleted)
            }

            def _column_eval_metric_id(column: Column) -> str | None:
                source_id = column.source_id or ""
                if "-sourceid-" in source_id:
                    return source_id.split("-sourceid-", 1)[1]
                return source_id or None

            def _is_deleted_eval_column(column: Column) -> bool:
                if column.source not in EVAL_COLUMN_SOURCES:
                    return False
                metric_id = _column_eval_metric_id(column)
                return bool(metric_id and metric_id in deleted_metric_ids)

            # V2 creation links variants by FK, not the legacy M2M relation.
            is_v2 = bool(experiment.snapshot_dataset_id)
            variants_qs = (
                experiment.experiment_datasets.filter(deleted=False).order_by(
                    "prompt_config__order", "created_at", "id"
                )
                if is_v2
                else experiment.experiments_datasets.filter(deleted=False).order_by(
                    "created_at", "id"
                )
            )
            variants = list(
                variants_qs.prefetch_related(
                    Prefetch(
                        "columns",
                        queryset=Column.no_workspace_objects.filter(
                            dataset=export_dataset, deleted=False
                        ).order_by("created_at", "id"),
                    )
                )
            )

            variant_column_ids = {
                column.id
                for exp_dataset in variants
                for column in exp_dataset.columns.all()
                if not _is_deleted_eval_column(column)
            }

            q_filter = Q(source__in=ALLOWED_DATASET_COLUMN_SOURCES)
            if experiment.column:
                q_filter |= Q(id=experiment.column.id)
            if active_metric_ids:
                q_filter |= Q(
                    source=SourceChoices.EVALUATION.value,
                    source_id__in=list(active_metric_ids),
                )
                q_filter |= Q(source=SourceChoices.EVALUATION_REASON.value)

            candidate_base_columns = list(
                Column.no_workspace_objects.filter(
                    q_filter,
                    deleted=False,
                    dataset=export_dataset,
                ).order_by("created_at", "id")
            )
            base_eval_column_ids = {
                str(column.id)
                for column in candidate_base_columns
                if column.source == SourceChoices.EVALUATION.value
                and not _is_deleted_eval_column(column)
                and str(column.source_id or "") in active_metric_ids
            }
            dataset_other_columns = []
            for column in candidate_base_columns:
                if _is_deleted_eval_column(column):
                    continue
                if column.source == SourceChoices.EVALUATION.value:
                    if str(column.source_id or "") not in active_metric_ids:
                        continue
                elif column.source == SourceChoices.EVALUATION_REASON.value:
                    metric_id = _column_eval_metric_id(column)
                    if not metric_id or metric_id not in active_metric_ids:
                        continue
                    raw_source_id = str(column.source_id or "")
                    if "-sourceid-" in raw_source_id:
                        parent_col_id = raw_source_id.split("-sourceid-", 1)[0]
                        if parent_col_id not in base_eval_column_ids:
                            continue
                    elif not is_v2:
                        continue
                dataset_other_columns.append(column)

            used_headers: set[str] = set()

            def _unique_header(candidate: str) -> str:
                header = candidate
                suffix = 2
                while header in used_headers:
                    header = f"{candidate} ({suffix})"
                    suffix += 1
                used_headers.add(header)
                return header

            ordered_columns: list[tuple[Column, str]] = []
            seen_column_ids: set[Any] = set()

            for column in dataset_other_columns:
                if column.id in seen_column_ids or column.id in variant_column_ids:
                    continue
                seen_column_ids.add(column.id)
                ordered_columns.append((column, _unique_header(column.name)))

            multi_variant = len(variants) > 1
            for exp_dataset in variants:
                for column in exp_dataset.columns.all():
                    if _is_deleted_eval_column(column) or column.id in seen_column_ids:
                        continue
                    seen_column_ids.add(column.id)
                    if multi_variant or column.name in used_headers:
                        preferred = (
                            f"{exp_dataset.name} - {column.name}"
                            if exp_dataset.name
                            else column.name
                        )
                    else:
                        preferred = column.name
                    ordered_columns.append((column, _unique_header(preferred)))

            rows = list(
                Row.no_workspace_objects.filter(
                    dataset=export_dataset, deleted=False
                ).order_by("order", "id")
            )
            num_rows = len(rows)

            export_column_ids = [col.id for col, _ in ordered_columns]
            cells = Cell.no_workspace_objects.filter(
                dataset=export_dataset,
                row__in=rows,
                column_id__in=export_column_ids,
                deleted=False,
            ).only("row_id", "column_id", "value", "value_infos")

            cell_value_map: dict[tuple[str, str], Any] = {}
            cell_meta_map: dict[tuple[str, str], dict[str, Any]] = {}
            for cell in cells:
                key = (str(cell.row_id), str(cell.column_id))
                cell_value_map[key] = cell.value
                raw_infos = cell.value_infos
                if isinstance(raw_infos, str):
                    try:
                        raw_infos = json.loads(raw_infos)
                    except (TypeError, ValueError):
                        raw_infos = None
                if isinstance(raw_infos, dict):
                    raw_meta = raw_infos.get("metadata")
                    if isinstance(raw_meta, str):
                        try:
                            raw_meta = json.loads(raw_meta)
                        except (TypeError, ValueError):
                            raw_meta = None
                    if isinstance(raw_meta, dict) and raw_meta:
                        cell_meta_map[key] = raw_meta

            export_data: dict[str, list[Any]] = {}
            for col, header in ordered_columns:
                col_id_str = str(col.id)
                values: list[Any] = [""] * num_rows
                response_times: list[Any] = [""] * num_rows
                total_tokens: list[Any] = [""] * num_rows
                costs: list[Any] = [""] * num_rows
                has_rt = False
                has_tokens = False
                has_cost = False

                for idx, row in enumerate(rows):
                    key = (str(row.id), col_id_str)
                    val = cell_value_map.get(key)
                    values[idx] = val if val is not None else ""
                    meta = cell_meta_map.get(key)
                    if meta:
                        rt = meta.get("response_time")
                        if rt is not None:
                            response_times[idx] = rt
                            has_rt = True
                        usage = meta.get("usage")
                        if isinstance(usage, dict):
                            toks = usage.get("total_tokens")
                            if toks is not None:
                                total_tokens[idx] = toks
                                has_tokens = True
                        cost = meta.get("cost")
                        if cost is not None and cost != {}:
                            if isinstance(cost, dict):
                                total_cost = cost.get("total_cost")
                                if total_cost is not None:
                                    costs[idx] = total_cost
                                    has_cost = True
                                elif cost_is_unknown(cost):
                                    costs[idx] = "Price unknown"
                                    has_cost = True
                            else:
                                costs[idx] = cost
                                has_cost = True

                export_data[header] = values
                if has_rt:
                    export_data[_unique_header(f"{header} - Response Time (ms)")] = (
                        response_times
                    )
                if has_tokens:
                    export_data[_unique_header(f"{header} - Total Tokens")] = (
                        total_tokens
                    )
                if has_cost:
                    export_data[_unique_header(f"{header} - Cost")] = costs

            df = pd.DataFrame(export_data)

            # Convert to CSV buffer
            buffer = io.BytesIO()
            df.to_csv(buffer, index=False, encoding="utf-8")
            buffer.seek(0)

            # Create the response with the file
            filename = f"{experiment.name or 'experiment'}.csv"
            response = FileResponse(
                buffer, as_attachment=True, filename=filename, content_type="text/csv"
            )

            return response

        except (Http404, APIException):
            raise
        except Exception as e:
            logger.exception(f"Error in downloading the dataset: {str(e)}")
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_DOWNLOAD_DATASET")
            )


class ExperimentsTableV2View(APIView):
    """
    V2 experiment API.
    POST /experiments/v2/ — Create experiment with structured configs.
    GET  /experiments/v2/<experiment_id>/ — Retrieve experiment detail.
    """

    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    @validated_request(
        query_serializer=ExperimentDetailV2QuerySerializer,
        responses={
            200: ExperimentV2DetailResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    @primary_required
    def get(self, request, experiment_id):
        from model_hub.services.results_catalog import (
            ResultsReadError,
            detail_results_projection,
        )
        from model_hub.services.results_grid import bound_response
        from model_hub.utils.workspace_scope import request_organization
        from tfc.utils.api_errors import build_error_envelope

        organization = request_organization(request)
        if organization is None:
            return self._gm.not_found("Experiment not found")

        try:
            experiment = (
                _scoped_experiment_queryset(request, organization)
                .select_related("dataset")
                .prefetch_related(
                    Prefetch(
                        "experiment_datasets",
                        queryset=ExperimentDatasetTable.objects.filter(
                            deleted=False
                        ).select_related(
                            "prompt_config__prompt_template",
                            "prompt_config__prompt_version",
                            "agent_config__graph",
                            "agent_config__graph_version",
                        ),
                    ),
                    "user_eval_template_ids",
                )
                .get(
                    id=experiment_id,
                    dataset__organization=organization,
                    dataset__deleted=False,
                    deleted=False,
                )
            )
        except ExperimentsTable.DoesNotExist:
            return self._gm.not_found("Experiment not found")

        query = request.validated_query_data
        try:
            projection = detail_results_projection(
                request,
                experiment,
                # Each run repeats its configuration: 500 of them never fit in
                # the answer an agent can read.
                limit=query.get(
                    "limit", 10 if getattr(request, "mcp_response", False) else 500
                ),
                offset=query["offset"],
            )
            serializer = _ExperimentDetailSerializer(
                experiment,
                context={
                    "organization_id": str(organization.id),
                    "request": request,
                    "results_projection": projection,
                },
            )
            return self._gm.success_response(bound_response(serializer.data))
        except ResultsReadError as exc:
            return Response(
                build_error_envelope(str(exc), status_code=exc.status),
                status=exc.status,
            )

    @validated_request(
        request_serializer=ExperimentCreateV2Serializer,
        responses={
            200: ExperimentCreateV2ResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    # shared-edit(F01): Commit every creation write before dispatching execution.
    @submit_transaction
    def post(self, request):
        return self._create_experiment(request)

    def _create_experiment(self, request, *, preview=False):
        from model_hub.services.experiment_submit import (
            ExecutionKeyConflict,
            keyed_submission,
            validate_execution_key,
        )

        data = request.validated_data
        organization = _request_organization(request)
        try:
            execution_key = validate_execution_key(
                request.headers.get("Idempotency-Key")
            )
            # Validate dataset belongs to org
            try:
                dataset = _scoped_dataset_queryset(request, organization).get(
                    id=data["dataset_id"],
                )
            except Dataset.DoesNotExist:
                return self._gm.not_found("Dataset not found")

            from model_hub.services.experiment_recording import (
                recording_metadata,
                source_available,
            )

            if not source_available(
                request,
                dataset,
                data.get("start_from_experiment_id"),
            ):
                return self._gm.not_found("Source experiment not found")
            carry_source = None
            if data.get("carry_over_from_experiment_id") is not None:
                if not source_available(
                    request,
                    dataset,
                    data["carry_over_from_experiment_id"],
                ):
                    return self._gm.not_found("Source experiment not found")
                carry_source = ExperimentsTable.no_workspace_objects.get(
                    pk=data["carry_over_from_experiment_id"], deleted=False
                )

            from model_hub.services.experiment_run_scope import (
                fits_native_snapshot,
                prepare_run_scope,
            )

            # shared-edit(F05): Resolve rows only after dataset admission.
            run_scope = prepare_run_scope(
                dataset, data, organization, getattr(request, "workspace", None)
            )

            # Validate column belongs to dataset (optional)
            column = None
            if data.get("column_id"):
                try:
                    column = Column.objects.get(
                        id=data["column_id"],
                        dataset=dataset,
                        deleted=False,
                    )
                except Column.DoesNotExist:
                    return self._gm.not_found("Column not found in dataset")

            # An earlier version of this same dataset, copied instead of the
            # current rows. Another dataset's version is not found.
            dataset_version = None
            if data.get("dataset_version_id") is not None:
                from model_hub.models.dataset_versions import DatasetVersion

                dataset_version = DatasetVersion.no_workspace_objects.filter(
                    id=data["dataset_version_id"],
                    dataset=dataset,
                    organization_id=dataset.organization_id,
                    workspace_id=dataset.workspace_id,
                    deleted=False,
                ).first()
                if dataset_version is None:
                    return self._gm.not_found("Dataset version not found")

            # shared-edit(F01): Serialize same-dataset creates and exact retries.
            # A preview keeps nothing, and its locks would stop everyone else's
            # work on the dataset until its count is done: it takes none.
            scoped = _scoped_dataset_queryset(request, organization)
            if not preview:
                scoped = scoped.select_for_update(of=("self",))
            try:
                dataset = scoped.get(id=dataset.id)
            except Dataset.DoesNotExist:
                return self._gm.not_found("Dataset not found")
            existing = (
                _scoped_experiment_queryset(request, organization)
                .select_for_update(of=("self",))
                .filter(name=data["name"], dataset=dataset)
                .first()
            )
            if existing:

                def _existing_response(prev_state=None):
                    wf_id = (prev_state or {}).get("workflow_id") or (
                        prev_state or {}
                    ).get("admission_id")
                    return self._gm.success_response(
                        {
                            "id": str(existing.id),
                            "experiment_id": str(existing.id),
                            "run_id": wf_id,
                            "name": existing.name,
                            "status": shown_status(existing),
                            "dataset_id": str(existing.dataset_id),
                            "snapshot_dataset_id": (
                                str(existing.snapshot_dataset_id)
                                if existing.snapshot_dataset_id
                                else None
                            ),
                            "experiment_type": existing.experiment_type,
                            "workflow_id": wf_id,
                            "message": (
                                f"Experiment created successfully. experiment_id={existing.id}"
                            ),
                        }
                    )

                if execution_key is not None:
                    previous = keyed_submission(existing, data, "create", execution_key)
                    if previous is not None:
                        return Submission(
                            str(existing.id),
                            _existing_response(previous),
                            admission_id=previous["admission_id"],
                        )
                    return self._gm.bad_request(
                        get_error_message("EXPERIMENT_NAME_EXISTS")
                    )
                if matching_submission(existing, data, "create"):
                    return Submission(
                        str(existing.id),
                        _existing_response(),
                    )
                return self._gm.bad_request(get_error_message("EXPERIMENT_NAME_EXISTS"))

            workspace = request_workspace(request)
            _validate_voice_prompt_references(
                data.get("prompt_config", []), organization, workspace
            )

            # Validate UI-selected prompt/agent versions BEFORE creating
            # experiment/snapshot to fail fast and avoid wasted compute.
            experiment_type = data.get("experiment_type", "llm")
            validated_prompt_versions = {}
            validated_agent_versions = {}
            # Each prompt entry's version id, by its place in prompt_config:
            # a copied prompt's is known only once it is saved below.
            prompt_version_ids = {}
            if experiment_type == "llm":
                for index, entry in enumerate(data["prompt_config"]):
                    if entry.get("target_type") in ("http", "harness"):
                        continue  # These never read prompt/version/model fields.
                    is_agent = bool(entry.get("agent_id")) and bool(
                        entry.get("agent_version")
                    )

                    if is_agent:
                        # The pair must be a live agent of the dataset's
                        # workspace; a draft raises ValueError (answered 400).
                        gv = resolve_agent_version(
                            dataset.id,
                            entry["agent_id"],
                            entry["agent_version"],
                            workspace=getattr(request, "workspace", None),
                        )

                        validated_agent_versions[entry["agent_version"]] = gv
                    else:
                        if entry.get("copy_of"):
                            # A copy of an experiment from before snapshots:
                            # its inline prompt is saved now, as the copy is.
                            saved, refusal = _copied_prompt(
                                request, organization, entry
                            )
                            if refusal is not None:
                                code, sentence = refusal
                                if code == 404:
                                    return self._gm.not_found(sentence)
                                return self._gm.bad_request(sentence)
                            prompt_id, version_id = saved
                        else:
                            prompt_id = entry["prompt_id"]
                            version_id = entry["prompt_version"]
                        try:
                            prompt_version = _scoped_prompt_version_queryset(
                                organization,
                                request=request,
                            ).get(id=version_id)
                        except PromptVersion.DoesNotExist:
                            return self._gm.bad_request(
                                f"PromptVersion {version_id} not found."
                            )

                        if str(prompt_version.original_template_id) != str(prompt_id):
                            return self._gm.bad_request(
                                "Selected prompt version does not belong to the selected prompt."
                            )
                        if prompt_version.is_draft:
                            return self._gm.bad_request(
                                f"Prompt '{prompt_version.original_template.name} {prompt_version.template_version}' is in draft state and cannot be used in experiments."
                            )

                        validated_prompt_versions[version_id] = prompt_version
                        prompt_version_ids[index] = version_id

            try:
                _check_eval_entries_before_write(
                    data.get("user_eval_metrics", []),
                    organization,
                    request=request,
                )
            except _EvalTemplateOutOfScope:
                return self._gm.not_found("Eval template not found")

            # Check caller and effective execution scope after agent/prompt validation, before any creation write.
            _can_ws_admit = (
                dataset.workspace is not None
                and request.user.can_access_workspace(dataset.workspace)
            )
            if _can_ws_admit:
                target_admission.create_entries_admitted(
                    data["prompt_config"],
                    graph_versions=_scoped_graph_versions(request),
                    dataset=dataset,
                    user=request.user,
                )

            # Validate template/KB organization and workspace scope FIRST,
            # then resolve every pin, before creating any experiment or snapshot.
            resolved_evals = _resolve_experiment_eval_entries(
                data.get("user_eval_metrics") or [],
                organization,
                getattr(request, "workspace", None),
            )

            # hook(F02): validate native graph configuration before any write.
            try:
                native_graph = _importlib.import_module(
                    "model_hub.services.experiment_native_graph"
                )
            except ModuleNotFoundError:
                native_graph = None

            if native_graph is not None:
                native_graph.validate_nodes(request, validated_agent_versions.values())

            # More rows than a native snapshot holds run on the classic path. HTTP
            # and harness sources cannot, so for them the snapshot still refuses.
            native_identity = _can_ws_admit and (
                any(
                    entry.get("target_type") in ("http", "harness")
                    for entry in data["prompt_config"]
                )
                or fits_native_snapshot(dataset, run_scope)
            )

            # Refused before the dataset is copied: the form asks for this count at
            # every change, and a dataset can hold any number of rows.
            if carry_source is not None:
                from model_hub.services.experiment_carry_over import refusal

                refused = refusal(
                    carry_source,
                    recorded=native_identity or dataset_version is not None,
                    dataset_version_id=dataset_version and dataset_version.pk,
                )
                if refused:
                    return self._gm.bad_request(refused)

            # Keep experiment and snapshot creation atomic if selected rows changed.
            with transaction.atomic():
                experiment = ExperimentsTable.objects.create(
                    name=data["name"],
                    description=data.get("description", ""),
                    dataset=dataset,
                    column=column,
                    experiment_type=experiment_type,
                    prompt_config=[],  # Deprecated — configs stored in EPC/EAC
                    user=request.user,
                    run_scope=run_scope,
                    run_metadata=recording_metadata(data.get("metadata", {}), data),
                    run_policy={
                        key: data[key]
                        for key in (
                            "error_policy",
                            "limits",
                            "trials",
                            "trial_reducer",
                            "max_concurrency",
                        )
                        if key in data
                    },
                )
                snapshot_dataset, column_mapping, row_mapping = create_dataset_snapshot(
                    dataset,
                    experiment,
                    lock_source=not preview,
                    **(
                        dict[str, Any](rows_from_version=dataset_version)
                        if dataset_version is not None
                        else (
                            dict[str, Any](native_identity=True)
                            if native_identity
                            else {}
                        )
                    ),
                )

            # Point experiment.column to the snapshot copy of the target column
            if column and column.id in column_mapping:
                experiment.column = column_mapping[column.id]
                experiment.save(update_fields=["column"])

            # Process prompt_config entries → create EDT + EPC/EAC
            order = 0

            for index, entry in enumerate(data["prompt_config"]):
                if entry.get("target_type") == "harness":
                    from model_hub.services.harness_experiment_source import (
                        persist_harness_source,
                    )

                    persist_harness_source(experiment, entry, order=order)
                    order += 1
                    continue
                if entry.get("target_type") == "http":
                    source = persist_http_source(experiment, entry, order=order)
                    create_http_output_column(experiment, source)
                    order += 1
                    continue
                is_agent = bool(entry.get("agent_id")) and bool(
                    entry.get("agent_version")
                )

                if is_agent:
                    # Agent entry → one EDT + one EAC
                    gv = validated_agent_versions.get(entry["agent_version"])
                    if not gv:
                        gv = resolve_agent_version(
                            dataset.id,
                            entry["agent_id"],
                            entry["agent_version"],
                            workspace=getattr(request, "workspace", None),
                        )

                    agent_name = (
                        entry.get("name") or f"{gv.graph.name} v{gv.version_number}"
                    )

                    edt = ExperimentDatasetTable.objects.create(
                        name=agent_name,
                        experiment=experiment,
                        status=StatusType.NOT_STARTED.value,
                    )

                    # The graph and version come from the loaded version.
                    eac = ExperimentAgentConfig.objects.create(
                        experiment_dataset=edt,
                        graph_id=gv.graph_id,
                        graph_version_id=gv.id,
                        name=agent_name,
                        order=order,
                    )

                    # Pre-create agent output columns (LLM + subgraph nodes)
                    from model_hub.views.experiment_runner import ExperimentRunner

                    ExperimentRunner.create_agent_output_columns(
                        eac, str(snapshot_dataset.id)
                    )

                    order += 1

                else:
                    # Prompt entry → one EDT + one EPC (1:1 mapping)
                    model_spec = entry.get("model")
                    model_params = entry.get("model_params", {})
                    configuration = entry.get("configuration", {})
                    output_format = entry.get("output_format", "string")
                    messages = entry.get("messages")
                    # Remap source column UUIDs → snapshot column UUIDs in messages
                    # so that populate_placeholders() can find them in the snapshot dataset
                    if messages and column_mapping:
                        from model_hub.views.utils.utils import update_column_id

                        col_id_str_mapping = {
                            str(old_id): str(new_col.id)
                            for old_id, new_col in column_mapping.items()
                        }
                        messages = [
                            update_column_id(dict(msg), col_id_str_mapping)
                            for msg in messages
                        ]
                    voice_input_column_id = entry.get("voice_input_column_id")
                    prompt_entry_name = entry.get("name", "")

                    # Validate prompt refs for LLM experiments
                    prompt_template = None
                    prompt_version = None
                    if experiment_type == "llm":
                        version_id = prompt_version_ids.get(
                            index, entry.get("prompt_version")
                        )
                        prompt_version = validated_prompt_versions.get(version_id)
                        if not prompt_version:
                            prompt_version = _scoped_prompt_version_queryset(
                                organization,
                                request=request,
                            ).get(id=version_id)
                        prompt_template = prompt_version.original_template

                    # Resolve voice_input_column for STT
                    voice_input_column = None
                    if voice_input_column_id:
                        # Map original column to snapshot column
                        voice_input_column = column_mapping.get(voice_input_column_id)
                        if not voice_input_column:
                            # Try direct lookup in snapshot
                            voice_input_column = Column.objects.filter(
                                id=voice_input_column_id,
                                dataset=snapshot_dataset,
                                deleted=False,
                            ).first()

                    # Parse model spec — can be string or dict (ModelSpec)
                    model_name, model_display_name, model_config = parse_model_spec(
                        model_spec
                    )

                    # Build EDT name
                    if prompt_entry_name:
                        edt_name = f"{prompt_entry_name}-{model_name}"
                    else:
                        edt_name = model_name

                    edt = ExperimentDatasetTable.objects.create(
                        name=edt_name,
                        experiment=experiment,
                        status=StatusType.NOT_STARTED.value,
                    )

                    ExperimentPromptConfig.objects.create(
                        experiment_dataset=edt,
                        prompt_template=prompt_template,
                        prompt_version=prompt_version,
                        name=edt_name,
                        model=model_name,
                        model_display_name=model_display_name,
                        model_config=model_config,
                        model_params=model_params,
                        configuration=configuration,
                        output_format=output_format,
                        order=order,
                        messages=messages,
                        voice_input_column=voice_input_column,
                    )

                    # Pre-create prompt output column
                    from model_hub.services.column_service import (
                        create_experiment_column,
                    )

                    col, _ = create_experiment_column(
                        dataset=snapshot_dataset,
                        source_id=edt.id,
                        name=edt_name,
                        output_format=output_format,
                        response_format=(
                            model_config.get("response_format")
                            if model_config
                            else None
                        ),
                        status=StatusType.NOT_STARTED.value,
                    )
                    edt.columns.add(col)

                    order += 1

            # Create eval metrics inline (matching AddExperimentEvalView pattern)
            eval_metrics_data = data.get("user_eval_metrics", [])
            if eval_metrics_data:
                created_metrics = _create_eval_metrics_inline(
                    eval_entries=eval_metrics_data,
                    experiment=experiment,
                    snapshot_dataset=snapshot_dataset,
                    organization=organization,
                    user=request.user,
                    column_mapping=column_mapping,
                    workspace=getattr(request, "workspace", None),
                    resolved=resolved_evals,
                )
                experiment.user_eval_template_ids.set(created_metrics)

                # Pre-create eval columns (requires EDT output columns to exist)
                from model_hub.views.experiment_runner import ExperimentRunner

                exp_runner = ExperimentRunner(experiment.id)
                exp_runner.load_experiment()
                exp_runner.empty_or_create_evals_column()

            # Build canonical column ordering for the snapshot
            _build_and_save_v2_column_order(experiment, snapshot_dataset)

            carry_plan = None
            if carry_source is not None:
                from model_hub.services import experiment_carry_over

                try:
                    carry_plan = experiment_carry_over.plan(
                        carry_source,
                        experiment,
                        workspace=workspace,
                        lock_source=not preview,
                    )
                except experiment_carry_over.CarryRefused as refusal:
                    return self._gm.bad_request(str(refusal))
                if preview:
                    # Everything written above is thrown away with this request.
                    transaction.set_rollback(True)
                    return self._gm.success_response(
                        {"carry_over": carry_plan.summary()}
                    )

            from model_hub.models.native_experiment_runs import NativeExperimentSnapshot

            _staged_native = NativeExperimentSnapshot.objects.filter(
                experiment=experiment
            ).exists()
            start_unstaged = None
            if _staged_native:
                submission = stage_submission(
                    experiment,
                    data,
                    "create",
                    max_concurrent_rows=data.get("max_concurrency", 10),
                    authorized_workspace=workspace,
                    execution_key=execution_key,
                    carry_plan=carry_plan,
                    carry_source=carry_source,
                )
                bind_http_submission(experiment, submission["admission_id"])
                workflow_id = submission.get("workflow_id") or submission.get(
                    "admission_id"
                )
            else:
                ensure_one_trial(experiment)
                # Refused here, a stored agent target undoes the whole create; the
                # start itself comes after the save.
                target_admission.ensure_v2_run_admitted(str(experiment.id))
                workflow_id = None

                def start_created(response):
                    started_id = _start_saved_experiment(
                        experiment,
                        max_concurrent_rows=data.get("max_concurrency", 10),
                    )
                    if started_id:
                        response.data["result"].update(
                            run_id=started_id, workflow_id=started_id
                        )
                    else:
                        response.data["result"]["message"] = (
                            "Experiment created, but its run did not start. "
                            f"Run it again. experiment_id={experiment.id}"
                        )

                start_unstaged = start_created

            response = self._gm.success_response(
                {
                    "id": str(experiment.id),
                    "experiment_id": str(experiment.id),
                    "run_id": workflow_id,
                    "name": experiment.name,
                    "status": experiment.status,
                    "dataset_id": str(experiment.dataset_id),
                    "snapshot_dataset_id": (
                        str(experiment.snapshot_dataset_id)
                        if experiment.snapshot_dataset_id
                        else None
                    ),
                    "experiment_type": experiment.experiment_type,
                    "workflow_id": workflow_id,
                    "message": (
                        f"Experiment created successfully. experiment_id={experiment.id}"
                    ),
                }
            )
            if carry_plan is not None:
                response.data["result"]["carry_over"] = carry_plan.summary()
            return Submission(str(experiment.id), response, start=start_unstaged)

        except target_admission.AgentTargetNotQualified as error:
            return target_admission.refusal_response(error)
        except (Http404, _EvalTemplateOutOfScope) as e:
            return self._gm.not_found(str(e))
        except ExecutionKeyConflict as error:
            return Response(
                {
                    "status": False,
                    "type": "about:blank",
                    "code": "execution_key_conflict",
                    "detail": str(error),
                    "message": str(error),
                },
                status=409,
            )
        except (EvalTemplate.DoesNotExist, ValueError) as e:
            return self._gm.bad_request(str(e))
        except Exception as e:
            logger.exception(f"Error creating V2 experiment: {str(e)}")
            return self._gm.bad_request(get_error_message("FAILED_TO_CREATE_EXP"))

    @validated_request(
        request_serializer=ExperimentUpdateV2Serializer,
        responses={
            200: ExperimentUpdateV2ResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    def put(self, request, experiment_id):
        if {"record", "start_from_experiment_id"}.intersection(request.validated_data):
            try:
                _rec_mod = _importlib.import_module(
                    "model_hub.views.experiment_recording"
                )
                update_recording_settings = _rec_mod.update_recording_settings
            except ModuleNotFoundError:
                update_recording_settings = None

            if update_recording_settings is not None:
                return _answer_without_credentials(
                    request,
                    update_recording_settings(request, experiment_id),
                )
            return self._gm.bad_request(
                "Recording settings endpoint is not available in this build"
            )
        if {"name", "description"}.intersection(request.validated_data):
            from model_hub.views.experiment_metadata import update_experiment_metadata

            return _answer_without_credentials(
                request,
                update_experiment_metadata(request, experiment_id),
            )
        # append_variant_response owns its transaction/admission boundary. Do not
        # nest its RPC under the normal PUT mutation transaction.
        if request.validated_data.get("append_only"):
            return self._put_update(request, experiment_id)
        return self._put_transaction(request, experiment_id)

    @submit_transaction
    def _put_transaction(self, request, experiment_id):
        return self._put_update(request, experiment_id)

    @submit_transaction
    def _put_http_transaction(self, request, experiment_id):
        organization = _request_organization(request)
        try:
            experiment = _lock_http_experiment(request, experiment_id, organization)
        except (Dataset.DoesNotExist, ExperimentsTable.DoesNotExist):
            return self._gm.not_found("Experiment not found")
        return self._put_http_locked(request, experiment)

    def _put_http_locked(self, request, experiment):
        from django.core.exceptions import ValidationError as DjangoValidationError
        from rest_framework.exceptions import ValidationError

        from model_hub.services.experiment_submit import ExecutionKeyConflict
        from model_hub.services.http_experiment_source import (
            _http_idle,
            preview_http_append_rows,
            stage_http_mutation,
            update_http_sources,
        )

        data = request.validated_data
        organization = _request_organization(request)
        workspace = request_workspace(request)
        if workspace is None or not request.user.can_write_to_workspace(workspace):
            return Response(
                {
                    "status": False,
                    "type": "about:blank",
                    "code": "permission_denied",
                    "detail": "Workspace write permission is required.",
                    "message": "Workspace write permission is required.",
                },
                status=403,
            )
        try:
            target_admission._experiment_context(str(experiment.pk), request=request)
            if data.get("append_only"):
                if data.get("preview"):
                    preview = preview_http_append_rows(experiment, data["row_ids"])
                    return self._gm.success_response(
                        HttpAppendRowsPreviewSerializer(preview).data
                    )
                submission = stage_http_mutation(
                    experiment,
                    data,
                    workspace,
                    request.headers.get("Idempotency-Key"),
                    operation="append",
                    actor=request.user,
                )
                _build_and_save_v2_column_order(experiment, experiment.snapshot_dataset)
                response = self._gm.success_response(
                    _ExperimentDetailSerializer(
                        experiment,
                        context={
                            "organization_id": str(organization.pk),
                            "request": request,
                        },
                    ).data
                )
                return Submission(
                    str(experiment.pk),
                    response,
                    admission_id=submission["admission_id"],
                )
            _http_idle(experiment)
            if "row_ids" in data:
                raise ValueError("Use Append to add rows to an HTTP experiment.")
            # As on create, in its words and shape (details.limits): HTTP
            # sources keep their own timeout_seconds. Nothing is written yet.
            if data.get("limits"):
                return self._gm.bad_request(
                    {
                        "limits": [
                            "HTTP sources use timeout_seconds; model token limits do not apply."
                        ]
                    }
                )
            new_column = experiment.column
            if "column_id" in data:
                new_column = None
                if data["column_id"] is not None:
                    new_column = Column.no_workspace_objects.filter(
                        pk=_experiment_column_id(experiment, data["column_id"]),
                        dataset_id=experiment.snapshot_dataset_id,
                        deleted=False,
                    ).first()
                    if new_column is None:
                        raise ValueError("Column not found in experiment snapshot.")
            resolved = None
            if "user_eval_metrics" in data:
                resolved = _resolve_experiment_eval_entries(
                    data["user_eval_metrics"],
                    organization,
                    workspace,
                    existing_metrics={
                        str(metric.pk): metric
                        for metric in experiment.user_eval_template_ids.all()
                    },
                )
            update_http_sources(experiment, data.get("prompt_config", []))
            # Saved for the next run (update_http_sources invalidated replay).
            from model_hub.services.experiment_run_scope import apply_run_settings

            apply_run_settings(experiment, data)
            if "column_id" in data:
                experiment.column = new_column
                experiment.save(update_fields=["column"])
            if "user_eval_metrics" in data:
                _diff_and_update_evals(
                    experiment,
                    data["user_eval_metrics"],
                    organization,
                    request.user,
                    workspace=workspace,
                    resolved=resolved,
                    save_only=True,
                )
            _build_and_save_v2_column_order(experiment, experiment.snapshot_dataset)
            # Save is deliberately not execution: existing HTTP receipts survive.
            return self._gm.success_response(
                _ExperimentDetailSerializer(
                    experiment,
                    context={
                        "organization_id": str(organization.pk),
                        "request": request,
                    },
                ).data
            )
        except target_admission.AgentTargetNotQualified as error:
            return target_admission.refusal_response(error)
        except ExecutionKeyConflict as error:
            return Response(
                {
                    "status": False,
                    "type": "about:blank",
                    "code": "execution_key_conflict",
                    "detail": str(error),
                    "message": str(error),
                },
                status=409,
            )
        except (ValueError, ValidationError, DjangoValidationError) as error:
            # A model refusal (UserEvalMetric.save runs full_clean) is Django's
            # ValidationError, not DRF's: say its field and message too.
            return self._gm.bad_request(_validation_text(error))

    def _put_update(self, request, experiment_id):
        """Update a V2 experiment with diff-based selective re-run.

        Editable fields: column_id, prompt_config, user_eval_metrics, and the
        run settings metadata, error_policy and limits (saved for the next
        run; they start nothing on their own).
        Re-run triggers (determined by fingerprint diffs, not field presence):
        - prompt_config has new/modified entries → re-run those configs + ALL dependent evals
        - user_eval_metrics has new/modified entries → re-run only those evals
        - column_id changed → delete old base eval columns, re-run base evals
        - If FE sends unchanged data, diffs return empty → no re-run
        """
        data = request.validated_data
        organization = _request_organization(request)

        try:
            experiments = _scoped_experiment_queryset(request, organization)
            if not data.get("append_only"):
                # Native binding/recording locks source dataset before experiment.
                # Preserve that order, then recheck scoped experiment membership.
                dataset_id = experiments.values_list("dataset_id", flat=True).get(
                    id=experiment_id
                )
                locked_dataset = (
                    _scoped_dataset_queryset(request, organization)
                    .select_for_update(of=("self",))
                    .filter(pk=dataset_id)
                    .first()
                )
                if locked_dataset is None:
                    raise ExperimentsTable.DoesNotExist
                experiments = experiments.select_for_update(of=("self",))
            experiment = experiments.get(
                id=experiment_id,
            )
        except ExperimentsTable.DoesNotExist:
            return self._gm.not_found("Experiment not found")
        # Every configuration this path edits lives on the snapshot, and the
        # run it would stage runs nothing for an experiment from before them.
        # Clearing column_id on a snapshotless experiment without inline prompts
        # touches no snapshot configuration and stages no rerun.
        edits_snapshot_or_rerun = bool(
            experiment.prompt_config
            or "prompt_config" in data
            or "user_eval_metrics" in data
            or data.get("append_only")
            or "row_ids" in data
            or data.get("column_id") is not None
        )
        refusal = (
            _presnapshot_refusal([experiment]) if edits_snapshot_or_rerun else None
        )
        if refusal:
            return self._gm.bad_request(refusal)
        # A copied inline prompt is saved only when its copy is created.
        if any(entry.get("copy_of") for entry in data.get("prompt_config") or []):
            return self._gm.bad_request(
                "A copied prompt is saved when its copy is created."
            )
        # As on create, in its words and shape (details.limits); the type
        # comes from the experiment (it is immutable).
        if data.get("limits") and experiment.experiment_type != "llm":
            return self._gm.bad_request(
                {"limits": ["Per-row limits require an LLM experiment."]}
            )

        try:
            if (
                (not data.get("append_only") and http_source_ids(experiment))
                or "row_ids" in data
                or any(
                    entry.get("target_type") == "http"
                    for entry in data.get("prompt_config", [])
                )
            ):
                if data.get("append_only"):
                    return self._put_http_transaction(request, experiment_id)
                return self._put_http_locked(request, experiment)
            workspace = request_workspace(request)
            _validate_voice_prompt_references(
                data.get("prompt_config", []), organization, workspace
            )
            if data.get("append_only"):
                from model_hub.services.experiment_append_variant import (
                    append_variant_response,
                )

                return _answer_without_credentials(
                    request,
                    append_variant_response(self, request, experiment_id, data),
                )

            from model_hub.services.experiment_submit import request_hash, state_of

            submission = state_of(experiment)
            if submission.get("request_hash") == request_hash(data, "update"):
                detail = _ExperimentDetailSerializer(
                    experiment,
                    context={
                        "organization_id": str(organization.id),
                        "request": request,
                    },
                )
                return Submission(
                    str(experiment.id), self._gm.success_response(detail.data)
                )
            if submission.get("state") == "pending":
                raise ValueError(
                    "Retry the unconfirmed submission before editing its configuration."
                )
            from model_hub.services.experiment_run_scope import (
                apply_run_settings,
                run_settings_change,
            )
            from model_hub.services.experiment_submit import (
                configuration_membership,
                ensure_native_idle,
                invalidate_accepted_replay,
                run_is_going,
            )

            # Runs read the stored policy while they go: one run never gets
            # two. A setting sent as it is stored changes nothing, so an edit
            # that sends one does not wait for the run.
            going = run_is_going(experiment)
            if run_settings_change(experiment, data) and going:
                raise ValueError(
                    "Wait for the current execution to finish before changing its run settings."
                )
            previous_membership = configuration_membership(experiment)

            # Eval templates and version pins resolve before anything changes:
            # a template the org cannot use or a pin that names no version is
            # a 400 with the experiment (column, prompts, evals) intact.
            resolved_evals = None
            if "user_eval_metrics" in data:
                stored_metrics = {
                    str(metric.id): metric
                    for metric in experiment.user_eval_template_ids.all()
                }
                _check_eval_entries_before_write(
                    data["user_eval_metrics"],
                    organization,
                    stored_metrics,
                    request=request,
                )
                resolved_evals = _resolve_experiment_eval_entries(
                    data["user_eval_metrics"],
                    organization,
                    getattr(request, "workspace", None),
                    existing_metrics=stored_metrics,
                )

            # New or changed prompt and agent refs are checked here too, before
            # the column change and the config writes below.
            if "prompt_config" in data:
                _check_config_entries_before_write(
                    experiment,
                    data["prompt_config"],
                    organization,
                    workspace=getattr(request, "workspace", None),
                    request=request,
                )

            # Validate incoming graph/version bindings before column/config writes.
            if (
                experiment.dataset.workspace is not None
                and request.user.can_access_workspace(experiment.dataset.workspace)
            ):
                target_admission.update_entries_admitted(
                    experiment,
                    data.get("prompt_config"),
                    graph_versions=_scoped_graph_versions(request),
                    user=request.user,
                )

            # --- Update column_id with change detection ---
            column_changed = False
            if "column_id" in data:
                old_column_id = experiment.column_id
                new_column_id = _experiment_column_id(experiment, data["column_id"])

                if new_column_id != old_column_id:
                    # Validate new column against snapshot dataset
                    if new_column_id is not None:
                        try:
                            column = Column.objects.get(
                                id=new_column_id,
                                dataset=experiment.snapshot_dataset,
                                deleted=False,
                            )
                        except Column.DoesNotExist:
                            return self._gm.not_found("Column not found in dataset")
                    else:
                        column = None

                    # Delete old base eval columns if old column existed
                    if old_column_id:
                        _delete_base_eval_columns(experiment)

                    experiment.column = column
                    experiment.save(update_fields=["column"])

                    # Trigger base eval re-run only if new column is set
                    if new_column_id is not None:
                        column_changed = True

            rerun_prompt_ids = []
            rerun_agent_ids = []
            rerun_eval_ids = []

            # --- Diff prompt_config: creates new EDTs, soft-deletes removed ones ---
            if "prompt_config" in data:
                rerun_prompt_ids, rerun_agent_ids = _diff_and_update_configs(
                    experiment,
                    data["prompt_config"],
                    organization,
                    workspace=getattr(request, "workspace", None),
                    request=request,
                )

                # Pre-create eval columns for new/changed targets, including
                # the just-materialized outputs of a changed graph version.
                if rerun_prompt_ids or rerun_agent_ids:
                    _precreate_eval_columns_for_configs(
                        experiment, rerun_prompt_ids, rerun_agent_ids
                    )

            # An evaluation-only edit during a run is saved now and scored when
            # the run has ended: starting it here would stop that run.
            scores_after_run = (
                going
                and experiment.status != StatusType.CANCELLED.value
                and not (rerun_prompt_ids or rerun_agent_ids or column_changed)
            )

            # --- Diff eval metrics: creates new UserEvalMetrics, updates M2M ---
            new_eval_ids = []
            if "user_eval_metrics" in data:
                rerun_eval_ids = _diff_and_update_evals(
                    experiment,
                    data["user_eval_metrics"],
                    organization,
                    request.user,
                    workspace=getattr(request, "workspace", None),
                    resolved=resolved_evals,
                    save_only=scores_after_run,
                )
                new_eval_ids = [
                    metric_id
                    for metric_id in rerun_eval_ids
                    if metric_id not in stored_metrics
                ]

            # --- Run settings: saved before staging, so the run this edit
            # starts (and every later one) is admitted with them. A finished
            # run keeps what it ran with.
            settings_changed = apply_run_settings(experiment, data)

            # Preserve classic unbound edits, but never change shared config or
            # cells while a canonical worker still owns an unfinished run (the
            # transaction rolls the edit back). Saving what is stored changes
            # nothing, and an added evaluation is no part of that run.
            membership = configuration_membership(experiment)
            edited = bool(
                rerun_prompt_ids
                or rerun_agent_ids
                or rerun_eval_ids
                or column_changed
                or settings_changed
                or membership != previous_membership
            )
            only_adds_evals = (
                scores_after_run
                and new_eval_ids == rerun_eval_ids
                and not settings_changed
                and membership[:-1] == previous_membership[:-1]
                and set(previous_membership[-1]) <= set(membership[-1])
            )
            if edited and not only_adds_evals:
                ensure_native_idle(experiment)

            # --- Trigger selective re-run only if diffs found actual changes ---
            needs_rerun = bool(
                rerun_prompt_ids or rerun_agent_ids or rerun_eval_ids or column_changed
            )
            logger.info(
                "NEED RUN",
                needs_rerun=needs_rerun,
                rerun_prompt_ids=rerun_prompt_ids,
                rerun_agent_ids=rerun_agent_ids,
                rerun_eval_ids=rerun_eval_ids,
                column_changed=column_changed,
            )

            # Rebuild column ordering after mutations
            if "prompt_config" in data or "user_eval_metrics" in data or column_changed:
                _build_and_save_v2_column_order(experiment, experiment.snapshot_dataset)

            from model_hub.models.native_experiment_runs import (
                NativeExperimentSnapshot,
            )

            _put_staged_native = False
            start_unstaged = None
            if needs_rerun and scores_after_run:
                invalidate_accepted_replay(experiment)
                try:
                    queue_waiting_rerun(
                        experiment,
                        {"user_eval_metric_ids": rerun_eval_ids},
                        workspace=workspace,
                        user=request.user,
                        new_metric_ids=new_eval_ids,
                    )
                except Exception:
                    logger.exception(
                        "waiting_rerun_not_started", experiment_id=str(experiment.id)
                    )
                    return self._gm.internal_server_error_response(
                        EVAL_RERUN_NOT_STARTED
                    )
            elif needs_rerun:
                if NativeExperimentSnapshot.objects.filter(
                    experiment=experiment
                ).exists():
                    stage_submission(
                        experiment,
                        data,
                        "update",
                        authorized_workspace=workspace,
                        actor=request.user,
                        rerun_prompt_config_ids=rerun_prompt_ids,
                        rerun_agent_config_ids=rerun_agent_ids,
                        rerun_eval_template_ids=rerun_eval_ids,
                        column_changed=column_changed,
                        **(
                            {
                                "max_concurrent_rows": experiment.run_policy[
                                    "max_concurrency"
                                ]
                            }
                            if "max_concurrency" in (experiment.run_policy or {})
                            else {}
                        ),
                    )
                    _put_staged_native = True
                else:
                    # An evaluation-only edit restarts the experiment's
                    # workflow, which would stop the run that is going. One
                    # that can't wait for the run (see above) is refused; the
                    # transaction rolls the edit back. Prompt, agent and
                    # column edits still restart the run.
                    eval_only = not (
                        rerun_prompt_ids or rerun_agent_ids or column_changed
                    )
                    if eval_only and run_is_going(experiment):
                        raise ValueError(EXPERIMENT_STILL_RUNNING)
                    selectors = {
                        "rerun_prompt_config_ids": rerun_prompt_ids,
                        "rerun_agent_config_ids": rerun_agent_ids,
                        "rerun_eval_template_ids": rerun_eval_ids,
                        "column_changed": column_changed,
                    }
                    # Refused here, a stored agent target undoes the edit; the
                    # start itself comes after the save.
                    target_admission.ensure_v2_run_admitted(
                        str(experiment.id), **selectors
                    )

                    def start_edited(_response):
                        _start_saved_experiment(experiment, **selectors)

                    start_unstaged = start_edited
            elif experiment.snapshot_dataset_id and edited:
                # A resent earlier request is no longer what is stored.
                invalidate_accepted_replay(experiment)

            from model_hub.services.results_catalog import detail_results_projection

            projection = detail_results_projection(request, experiment)
            exp_serializer = _ExperimentDetailSerializer(
                experiment,
                context={
                    "organization_id": str(organization.id),
                    "request": request,
                    "results_projection": projection,
                },
            )
            response = self._gm.success_response(exp_serializer.data)
            return (
                Submission(str(experiment.id), response, start=start_unstaged)
                if _put_staged_native or start_unstaged is not None
                else response
            )

        except target_admission.AgentTargetNotQualified as error:
            return target_admission.refusal_response(error)
        except Http404 as e:
            return self._gm.not_found(str(e))
        except (EvalTemplate.DoesNotExist, ValueError) as e:
            return self._gm.bad_request(str(e))
        except Exception as e:
            logger.exception(f"Error updating V2 experiment: {str(e)}")
            return self._gm.bad_request(get_error_message("FAILED_TO_UPDATE_EXP"))


class ExperimentsTableV2CreateView(ExperimentsTableV2View):
    http_method_names = ["post", "options"]


class ExperimentsTableV2CarryOverPreviewView(ExperimentsTableV2View):
    """What carrying over from an earlier experiment would copy. Writes nothing."""

    http_method_names = ["post", "options"]

    @validated_request(
        request_serializer=ExperimentCarryOverPreviewSerializer,
        responses={
            200: ExperimentCarryOverPreviewResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    def post(self, request):
        # The create itself, thrown away: its count is what a create would carry.
        # A preview has no name of its own, so it never meets a saved experiment.
        request.validated_data["name"] = f"carry-over-preview-{uuid.uuid4().hex}"
        with transaction.atomic():
            try:
                return self._create_experiment(request, preview=True)
            finally:
                transaction.set_rollback(True)


class ExperimentsTableV2DetailView(ExperimentsTableV2View):
    http_method_names = ["get", "put", "options"]


# =============================================================================
# V2 Helpers
# =============================================================================


def _build_column_mapping_from_snapshot(snapshot_dataset):
    """Build {original_col_UUID: snapshot_Column} mapping from snapshot columns.

    Snapshot columns store the original column ID in their source_id field.
    This reconstructs the column_mapping that was used during snapshot creation,
    so eval mappings can be translated from original to snapshot column UUIDs.
    """
    if not snapshot_dataset:
        return {}

    import uuid as _uuid_mod

    column_mapping = {}
    for col in Column.objects.filter(dataset=snapshot_dataset, deleted=False):
        if col.source_id:
            try:
                original_id = _uuid_mod.UUID(str(col.source_id))
                column_mapping[original_id] = col
            except (ValueError, AttributeError):
                pass
    return column_mapping


def _experiment_column_id(experiment, column_id):
    """The experiment's own copy of a dataset column that an edit names.

    The edit form lists the dataset's columns; the experiment stores and reads the
    copy it made of them. An id of the copy, or the stored one, stays as it is.
    """
    if column_id is None or column_id == experiment.column_id:
        return column_id
    copied = _build_column_mapping_from_snapshot(experiment.snapshot_dataset).get(
        column_id
    )
    return copied.id if copied is not None else column_id


def _build_and_save_v2_column_order(experiment, snapshot_dataset):
    """Build canonical column ordering and save to snapshot_dataset.column_order.

    Order: base_column → EDT output cols (prompt_config order) → eval cols → other dataset cols.
    """
    from django.db.models import F, IntegerField, Value
    from django.db.models.functions import Cast, Coalesce

    ordered = []
    seen = set()

    def _add(col_id_str):
        if col_id_str not in seen:
            seen.add(col_id_str)
            ordered.append(col_id_str)

    # 1. Base column first
    if experiment.column_id:
        _add(str(experiment.column_id))

    # 2. EDT output columns in prompt_config order
    edt_qs = (
        experiment.experiment_datasets.filter(deleted=False)
        .annotate(
            config_order=Coalesce(
                F("prompt_config__order"),
                F("agent_config__order"),
                Cast(F("legacy_prompt_config__order"), IntegerField()),
                Value(999),
            )
        )
        .order_by("config_order")
    )
    for edt in edt_qs:
        output_cols = list(
            edt.columns.filter(deleted=False, source=SourceChoices.EXPERIMENT.value)
        )
        # For agent EDTs, sort by topological order
        try:
            eac = edt.agent_config
            from agent_playground.services.engine.analyzer import GraphAnalyzer

            topology = GraphAnalyzer.analyze(eac.graph_version_id)
            node_order = {
                str(nid): pos for pos, nid in enumerate(topology.topological_order)
            }
            output_cols.sort(
                key=lambda c: node_order.get((c.metadata or {}).get("node_id", ""), 999)
            )
        except Exception:
            pass  # Not an agent EDT or analysis failed — keep creation order
        for col in output_cols:
            _add(str(col.id))

    # 3. Eval columns (all types, by created_at)
    eval_sources = [
        SourceChoices.EVALUATION.value,
        SourceChoices.EVALUATION_REASON.value,
        SourceChoices.EXPERIMENT_EVALUATION.value,
        SourceChoices.EXPERIMENT_EVALUATION_TAGS.value,
    ]
    eval_cols = Column.objects.filter(
        dataset=snapshot_dataset, deleted=False, source__in=eval_sources
    ).order_by("created_at")
    for col in eval_cols:
        _add(str(col.id))

    # 4. Remaining dataset columns (preserve original order from snapshot)
    existing_order = snapshot_dataset.column_order or []
    for uid in existing_order:
        _add(uid)
    # Catch any dataset columns not in existing_order
    other_cols = Column.objects.filter(
        dataset=snapshot_dataset,
        deleted=False,
        source__in=[SourceChoices.OTHERS.value, SourceChoices.RUN_PROMPT.value],
    ).order_by("created_at")
    for col in other_cols:
        _add(str(col.id))

    snapshot_dataset.column_order = ordered
    snapshot_dataset.save(update_fields=["column_order"])


def _translate_eval_mapping(mapping, column_mapping):
    """Translate original column UUIDs in eval mapping to snapshot column UUIDs.

    Skips special values ("output", "prompt_chain") and non-UUID values.
    Handles UUID.json.path format (translates just the UUID prefix).
    """

    if not mapping or not column_mapping:
        return mapping

    translated = {}
    for key, value in mapping.items():
        if isinstance(value, list):
            translated[key] = [
                _translate_single_mapping_value(v, column_mapping) for v in value
            ]
        else:
            translated[key] = _translate_single_mapping_value(value, column_mapping)
    return translated


def _translate_single_mapping_value(value, column_mapping):
    """Translate a single mapping value if it's a column UUID."""
    from model_hub.views.eval_runner import (
        _extract_column_id_and_path,
        _is_special_mapping_value,
    )

    if not value or not isinstance(value, str):
        return value
    if _is_special_mapping_value(value):
        return value

    from uuid import UUID as _UUID

    base_id, json_path = _extract_column_id_and_path(value)
    try:
        original_uuid = _UUID(base_id)
    except (ValueError, AttributeError):
        return value  # Not a UUID — keep as-is

    snapshot_col = column_mapping.get(original_uuid)
    if snapshot_col:
        new_id = str(snapshot_col.id)
        return f"{new_id}.{json_path}" if json_path else new_id
    return value  # No mapping found — keep original


def _validate_experiment_eval_mapping_columns(
    mapping, eval_dataset, *, is_snapshot: bool = False
):
    """Reject column UUIDs in ``mapping`` that do not belong to ``eval_dataset``."""
    if not isinstance(mapping, dict) or eval_dataset is None:
        return

    from uuid import UUID as _UUID

    from model_hub.views.eval_runner import (
        _extract_column_id_and_path,
        _is_knowledge_base_uuid,
        _is_special_mapping_value,
    )

    candidate_uuids: list[str] = []
    raw_by_norm: dict[str, str] = {}
    for raw_val in mapping.values():
        items = raw_val if isinstance(raw_val, list) else [raw_val]
        for item in items:
            if not item or not isinstance(item, str):
                continue
            stripped = item.strip()
            if not stripped or _is_special_mapping_value(stripped):
                continue
            if "{{" in stripped and "}}" in stripped:
                continue
            base_ref, _ = _extract_column_id_and_path(stripped)
            if not base_ref or not isinstance(base_ref, str):
                continue
            try:
                norm_uuid = str(_UUID(base_ref))
            except (ValueError, AttributeError):
                continue
            if _is_knowledge_base_uuid(norm_uuid, eval_dataset):
                continue
            if norm_uuid not in raw_by_norm:
                candidate_uuids.append(norm_uuid)
                raw_by_norm[norm_uuid] = base_ref

    if not candidate_uuids:
        return

    valid_ids = {
        str(col_id)
        for col_id in Column.objects.filter(
            dataset=eval_dataset,
            id__in=candidate_uuids,
            deleted=False,
        ).values_list("id", flat=True)
    }
    invalid_ids = [raw_by_norm[uid] for uid in candidate_uuids if uid not in valid_ids]
    if invalid_ids:
        scope = "snapshot dataset" if is_snapshot else "dataset"
        joined = ", ".join(f"'{cid}'" for cid in invalid_ids)
        label = "ID" if len(invalid_ids) == 1 else "IDs"
        verb = "does" if len(invalid_ids) == 1 else "do"
        raise ValueError(
            f"Invalid column {label} {joined} in evaluation mapping: "
            f"{verb} not belong to the experiment's {scope}."
        )


def _validate_eval_metric_mapping(template, config):
    from model_hub.utils.eval_validators import (
        get_required_mapping_keys_for_template,
        validate_required_key_mapping,
    )

    missing_keys = validate_required_key_mapping(
        (config or {}).get("mapping", {}),
        get_required_mapping_keys_for_template(template),
    )
    if missing_keys:
        raise ValueError(f"Missing required mapping keys: {', '.join(missing_keys)}")


def _kb_id_in_organization(kb_id, organization):
    """True when ``kb_id`` is empty or names a live knowledge base in the org."""
    if not kb_id:
        return True
    from model_hub.models.develop_dataset import KnowledgeBaseFile

    return KnowledgeBaseFile.no_workspace_objects.filter(
        id=kb_id, organization=organization
    ).exists()


def _stored_eval_params_unchanged(stored: Any, entry: dict[str, Any]) -> bool:
    """True when an existing metric keeps its template and its stored params.

    Rows saved before params were checked may hold no params. Sending such a
    row back unchanged must neither fail the params check nor re-run the eval.
    Absent, None and empty params count as equal.
    """
    if stored is None:
        return False
    if str(stored.template_id) != str(entry.get("template_id")):
        return False
    stored_params = (stored.config or {}).get("params") or {}
    incoming_params = (entry.get("config") or {}).get("params") or {}
    return stored_params == incoming_params


def _check_eval_entries_before_write(
    eval_entries: list[dict[str, Any]],
    organization: Any,
    stored_by_id: dict[str, Any] | None = None,
    *,
    request: Any = None,
) -> dict[str, EvalTemplate]:
    """Check every eval entry before any experiment or eval metric write.

    Every knowledge base must be in the organization, every template must be
    built-in or owned by the organization, and every required mapping key must
    be mapped. An existing metric in ``stored_by_id`` (keyed by metric id) that
    keeps its stored kb_id, or its template and stored params, is left as is
    for that check, so older rows keep working.

    Returns the templates keyed by template id. Raises ValueError on the first
    refusal; a template refusal raises _EvalTemplateOutOfScope.
    """
    stored_by_id = stored_by_id or {}
    for entry in eval_entries:
        stored = stored_by_id.get(str(entry["id"])) if entry.get("id") else None
        kb_id = entry.get("kb_id")
        if stored is not None and str(stored.kb_id or "") == str(kb_id or ""):
            continue
        if not _kb_id_in_organization(kb_id, organization):
            raise ValueError("Knowledge base not found")

    templates: dict[str, EvalTemplate] = {}
    for entry in eval_entries:
        template_key = str(entry["template_id"])
        if template_key in templates:
            continue
        template = _scoped_eval_template(
            organization, entry["template_id"], request=request
        )
        if template is None:
            raise _EvalTemplateOutOfScope("Eval template not found")
        templates[template_key] = template

    # Mapping translation to snapshot column ids keeps keys and empty values,
    # so checking the incoming mapping gives the same answer as the helpers.
    for entry in eval_entries:
        template = templates[str(entry["template_id"])]
        _validate_eval_metric_mapping(template, entry.get("config"))
        entry_weight_overrides(entry, template)
        stored = stored_by_id.get(str(entry["id"])) if entry.get("id") else None
        if _stored_eval_params_unchanged(stored, entry):
            continue
        normalize_eval_runtime_config(template.config, entry.get("config"))
    return templates


def _validation_text(error):
    """Plain words from a validation error: each field and its message, no repr."""
    from django.core.exceptions import ValidationError as DjangoValidationError
    from rest_framework.exceptions import ValidationError

    detail: Any
    if isinstance(error, ValidationError):
        detail = error.detail
    elif isinstance(error, DjangoValidationError):
        detail = error.message_dict if hasattr(error, "error_dict") else error.messages
    else:
        return str(error)

    def parts(value, path):
        if isinstance(value, dict):
            for key, item in value.items():
                field = () if key in ("__all__", "non_field_errors") else (str(key),)
                yield from parts(item, (*path, *field))
        elif isinstance(value, (list, tuple)):
            for item in value:
                yield from parts(item, path)
        else:
            yield f"{'.'.join(path)}: {value}" if path else str(value)

    return " ".join(parts(detail, ()))


def _check_config_entries_before_write(
    experiment: Any,
    config_entries: list[dict[str, Any]],
    organization: Any,
    *,
    workspace: Any = None,
    request: Any = None,
) -> None:
    """Check prompt and agent refs before any V2 experiment update write.

    Runs the lookups of _diff_and_update_configs ahead of the column, config
    and eval writes, with the same messages. An entry can reuse its stored
    agent refs only if its id occurs once: the diff applies entries in order.
    Agent refs resolve in the workspace that holds the experiment's dataset;
    ``workspace`` is the request's workspace and, when given, must be that one.
    Raises ValueError on the first refusal.
    """
    if experiment.experiment_type != "llm":
        return

    stored_epc_rows = ExperimentPromptConfig.objects.filter(
        experiment_dataset__experiment=experiment,
        experiment_dataset__deleted=False,
    ).select_related("prompt_template", "prompt_version")
    stored_epcs: dict[str, Any] = {str(epc.id): epc for epc in stored_epc_rows}
    stored_eac_rows = ExperimentAgentConfig.objects.filter(
        experiment_dataset__experiment=experiment,
        experiment_dataset__deleted=False,
    )
    stored_agent_refs = {
        str(eac.id): (str(eac.graph_id), str(eac.graph_version_id))
        for eac in stored_eac_rows
    }
    id_counts = Counter(str(e["id"]) for e in config_entries if e.get("id"))
    validated_agent_versions: list[Any] = []

    for entry in config_entries:
        if entry.get("target_type") in ("http", "harness"):
            continue
        entry_id = str(entry["id"]) if entry.get("id") else None
        if entry.get("agent_id") and entry.get("agent_version"):
            incoming_agent_refs = (str(entry["agent_id"]), str(entry["agent_version"]))
            if (
                entry_id
                and id_counts[entry_id] == 1
                and incoming_agent_refs == stored_agent_refs.get(entry_id)
            ):
                continue
            gv = resolve_agent_version(
                experiment.dataset_id,
                entry["agent_id"],
                entry["agent_version"],
                workspace=workspace,
            )
            validated_agent_versions.append(gv)
            continue

        if not entry.get("prompt_id"):
            continue
        stored_epc = stored_epcs.get(entry_id) if entry_id else None
        incoming_refs = (
            str(entry.get("prompt_id") or ""),
            str(entry.get("prompt_version") or ""),
        )
        prompt_template = None
        prompt_version = None
        if stored_epc is not None and incoming_refs == (
            str(stored_epc.prompt_template_id or ""),
            str(stored_epc.prompt_version_id or ""),
        ):
            prompt_template = stored_epc.prompt_template
            prompt_version = stored_epc.prompt_version
        else:
            effective_workspace = workspace or getattr(
                experiment.dataset, "workspace", None
            )
            prompt_template = (
                _scoped_prompt_template_queryset(
                    organization,
                    request=request,
                    workspace=effective_workspace,
                )
                .filter(id=entry["prompt_id"])
                .first()
            )
            if prompt_template is None:
                raise ValueError(f"Prompt {entry['prompt_id']} not found.")
            prompt_version_id = entry.get("prompt_version")
            if prompt_version_id:
                prompt_version = (
                    _scoped_prompt_version_queryset(
                        organization,
                        request=request,
                        workspace=effective_workspace,
                    )
                    .filter(
                        id=prompt_version_id,
                        original_template=prompt_template,
                    )
                    .first()
                )
                if prompt_version is None:
                    raise ValueError(f"PromptVersion {prompt_version_id} not found.")
        if prompt_version is not None and prompt_version.is_draft:
            template_name = prompt_template.name if prompt_template else ""
            raise ValueError(
                f"Prompt '{template_name} {prompt_version.template_version}' is in "
                "draft state and cannot be used in experiments."
            )

    if validated_agent_versions and request is not None:
        try:
            native_graph = _importlib.import_module(
                "model_hub.services.experiment_native_graph"
            )
        except ModuleNotFoundError:
            native_graph = None
        if native_graph is not None:
            native_graph.validate_nodes(request, validated_agent_versions)


def _create_eval_metrics_inline(
    eval_entries,
    experiment,
    snapshot_dataset,
    organization,
    user,
    column_mapping=None,
    workspace=None,
    resolved=None,
):
    """Create UserEvalMetric records inline during experiment creation/update.

    Matches AddExperimentEvalView pattern (views/experiments.py:2024-2034):
    - Sets status=EXPERIMENT_EVALUATION
    - Sets source_id=experiment.id
    - Resolves each template among the system templates and the
      organization's templates in ``workspace`` or in no workspace
    - Accepts a kb_id only for a knowledge base file of the organization in
      ``workspace``

    Args:
        eval_entries: List of validated eval config dicts (from EvalMetricEntrySerializer).
        experiment: The ExperimentsTable instance.
        snapshot_dataset: The snapshot Dataset to bind evals to.
        organization: The organization.
        user: The user creating the eval.
        column_mapping: Optional dict {original_col_id: snapshot_column} for translating
            mapping UUIDs from original dataset to snapshot dataset.
        workspace: The workspace from the request header.
        resolved: Optional ``[(template, pin)]`` from ``resolve_eval_entries``
            (the creation view resolves before writing); resolved here if absent.
            The template must be one the organization can use, and the pin is
            stored on ``pinned_version`` (the runners read it).

    Returns:
        List of created UserEvalMetric instances.
    """
    if resolved is None:
        resolved = _resolve_experiment_eval_entries(
            eval_entries, organization, workspace
        )
    # Also enforce scope for callers passing pre-resolved template/pin pairs.
    _require_eval_metric_entries(eval_entries, organization, workspace)
    created = []
    for entry, (template, pin) in zip(eval_entries, resolved, strict=True):
        config = _with_default_reason_column(entry["config"])
        # Translate original column UUIDs in mapping to snapshot column UUIDs
        if column_mapping and config.get("mapping"):
            config = {
                **config,
                "mapping": _translate_eval_mapping(config["mapping"], column_mapping),
            }

        _validate_eval_metric_mapping(template, config)
        config = normalize_eval_runtime_config(template.config, config)

        metric = UserEvalMetric.objects.create(
            **prepare_experiment_eval(entry, template, pin, config=config),
            organization=organization,
            workspace=workspace,
            dataset=snapshot_dataset,
            status=StatusType.EXPERIMENT_EVALUATION.value,
            source_id=str(experiment.id),
            user=user,
        )
        created.append(metric)
    return created


def _delete_base_eval_columns(experiment):
    """Soft-delete base eval columns (and their reason columns) on the snapshot dataset.

    Base eval columns have source_id = str(user_eval_metric.id) and live on the
    snapshot dataset.  Reason columns follow the pattern
    "{eval_col_id}-sourceid-{user_eval_metric_id}".
    """
    from django.utils import timezone

    from model_hub.models.choices import SourceChoices
    from model_hub.models.develop_dataset import Column

    snapshot_ds = experiment.snapshot_dataset
    if not snapshot_ds:
        return

    eval_metric_ids = list(
        experiment.user_eval_template_ids.values_list("id", flat=True)
    )
    str_metric_ids = [str(mid) for mid in eval_metric_ids]

    base_eval_cols = Column.objects.filter(
        dataset=snapshot_ds,
        source__in=[
            SourceChoices.EVALUATION.value,
            SourceChoices.EVALUATION_TAGS.value,
        ],
        source_id__in=str_metric_ids,
        deleted=False,
    )

    base_col_ids = list(base_eval_cols.values_list("id", flat=True))

    # Find associated reason columns
    reason_source_ids = []
    for col_id in base_col_ids:
        for metric_id in str_metric_ids:
            reason_source_ids.append(f"{col_id}-sourceid-{metric_id}")

    now = timezone.now()
    bulk_soft_delete(base_eval_cols, now=now)

    if reason_source_ids:
        bulk_soft_delete(
            Column.objects.filter(
                dataset=snapshot_ds,
                source=SourceChoices.EVALUATION_REASON.value,
                source_id__in=reason_source_ids,
                deleted=False,
            ),
            now=now,
        )


@transaction.atomic
def _soft_delete_edt_and_columns(edt):
    """Soft-delete an ExperimentDatasetTable and its associated experiment columns.

    Deletes both the M2M-linked columns (prompt output) AND per-EDT eval
    columns whose source_id embeds the EDT id (format:
    ``{edt.id}-{col.id}-sourceid-{metric_id}``).
    """
    from django.utils import timezone

    from model_hub.models.experiments import ExperimentRun
    from model_hub.models.native_experiment_runs import NativeRunBinding
    from model_hub.services.native_run_projection import project_run

    # Same lock order as native writers: dataset, experiment, run. Validate
    # BEFORE retiring anything; corrupt/foreign references must not disappear
    # behind a filter. Never delete immutable items, receipts or binding rows.
    dataset = Dataset.no_workspace_objects.select_for_update().get(
        pk=edt.experiment.dataset_id, deleted=False
    )
    ExperimentsTable.no_workspace_objects.select_for_update().get(
        pk=edt.experiment_id, dataset=dataset, deleted=False
    )
    run_ids = NativeRunBinding.objects.filter(variant=edt).values_list(
        "run_id", flat=True
    )
    runs = list(
        ExperimentRun.no_workspace_objects.select_for_update()
        .filter(pk__in=run_ids, deleted=False)
        .order_by("id")
    )
    for run in runs:
        project_run(run, dataset=dataset)
        if run.status not in {"completed", "partial", "failed", "cancelled"}:
            raise ValueError(
                "Wait for or cancel the bound execution before removing its variant."
            )
    now = timezone.now()
    bulk_soft_delete(
        ExperimentRun.no_workspace_objects.filter(pk__in=[run.pk for run in runs]),
        now=now,
    )
    # get_baseline already excludes deleted runs; no live pin or run catalog
    # can point at a retired variant. The historical pin/evidence stays stored.
    snapshot_dataset = edt.experiment.snapshot_dataset

    # Collect per-EDT eval columns before deleting M2M-linked columns because
    # eval columns may also be present in edt.columns.
    edt_id_prefix = str(edt.id)
    eval_cols = Column.objects.filter(
        dataset=snapshot_dataset,
        source__in=[
            SourceChoices.EXPERIMENT_EVALUATION.value,
            SourceChoices.EXPERIMENT_EVALUATION_TAGS.value,
        ],
        source_id__startswith=edt_id_prefix,
        deleted=False,
    )
    eval_col_keys = list(eval_cols.values_list("id", "source_id"))

    # 1. Soft-delete M2M-linked columns (prompt output and any linked evals)
    bulk_soft_delete(edt.columns.filter(deleted=False), now=now)

    # 2. Soft-delete per-EDT eval columns + their reason columns
    bulk_soft_delete(eval_cols, now=now)

    if eval_col_keys:
        reason_source_ids = []
        for col_id, source_id in eval_col_keys:
            if source_id and "-sourceid-" in source_id:
                metric_id = source_id.rsplit("-sourceid-", 1)[1]
                reason_source_ids.append(f"{col_id}-sourceid-{metric_id}")
        bulk_soft_delete(
            Column.objects.filter(
                dataset=snapshot_dataset,
                source=SourceChoices.EVALUATION_REASON.value,
                source_id__in=reason_source_ids,
                deleted=False,
            ),
            now=now,
        )

    bulk_soft_delete(
        ExperimentDatasetTable.objects.filter(id=edt.id),
        now=now,
    )


def _precreate_eval_columns_for_configs(
    experiment, prompt_config_ids, agent_config_ids
):
    """Pre-create per-EDT eval columns for newly added prompt/agent configs.

    Delegates to ExperimentRunner.precreate_eval_columns_for_edts which
    creates eval columns only for the specified EDTs without resetting
    any existing cells.
    """
    from model_hub.views.experiment_runner import ExperimentRunner

    new_edt_ids = set()

    if prompt_config_ids:
        edt_ids = ExperimentPromptConfig.objects.filter(
            id__in=prompt_config_ids,
            experiment_dataset__deleted=False,
        ).values_list("experiment_dataset_id", flat=True)
        new_edt_ids.update(edt_ids)

    if agent_config_ids:
        edt_ids = ExperimentAgentConfig.objects.filter(
            id__in=agent_config_ids,
            experiment_dataset__deleted=False,
        ).values_list("experiment_dataset_id", flat=True)
        new_edt_ids.update(edt_ids)

    if not new_edt_ids:
        return

    exp_runner = ExperimentRunner(experiment.id)
    exp_runner.load_experiment()
    exp_runner.precreate_eval_columns_for_edts(list(new_edt_ids))


def _has_prompt_config_changed(
    epc,
    entry,
    model_name,
    model_config,
    per_model_params,
    configuration,
    output_format,
    messages,
    voice_input_column,
):
    """Check if any output-affecting field on a prompt config has changed."""
    if str(epc.prompt_template_id or "") != str(entry.get("prompt_id") or ""):
        return True
    if str(epc.prompt_version_id or "") != str(entry.get("prompt_version") or ""):
        return True
    if epc.model != model_name:
        return True
    from model_hub.services.experiment_config_resolver import prompt_settings_changed

    if prompt_settings_changed(epc, model_config, per_model_params, configuration):
        return True
    if epc.output_format != output_format:
        return True
    if json.dumps(epc.messages or [], sort_keys=True) != json.dumps(
        messages or [], sort_keys=True
    ):
        return True
    if str(epc.voice_input_column_id or "") != str(
        entry.get("voice_input_column_id") or ""
    ):
        return True
    return False


def _update_epc_fields(
    epc,
    entry,
    model_name,
    model_display_name,
    model_config,
    per_model_params,
    configuration,
    output_format,
    messages,
    voice_input_column,
    prompt_template,
    prompt_version,
):
    """Update EPC fields in-place and save."""
    epc.prompt_template = prompt_template
    epc.prompt_version = prompt_version
    epc.model = model_name
    epc.model_display_name = model_display_name
    epc.model_config = model_config
    epc.model_params = per_model_params
    epc.configuration = configuration
    epc.output_format = output_format
    epc.messages = messages
    epc.voice_input_column = voice_input_column

    new_name = entry.get("name")
    if new_name:
        edt_name = f"{new_name}-{model_name}" if new_name else model_name
        epc.name = edt_name
        epc.experiment_dataset.name = edt_name
        epc.experiment_dataset.save(update_fields=["name"])

    epc.save()


def _diff_and_update_configs(
    experiment,
    new_entries,
    organization=None,
    *,
    workspace=None,
    request=None,
    append_only=False,
):
    """Diff old EPC/EAC configs with new entries using ID-based matching.

    For each entry in new_entries:
    - Has id → EXISTING config: compare fields, update in-place if changed
    - No id → NEW config: create EDT + EPC/EAC + pre-create columns
    - Old IDs not in update → REMOVED: soft-delete EDT + columns

    Agent versions, prompt templates and prompt versions are looked up in
    ``request``'s organization and workspace; an agent version must belong to
    the entry's agent.

    Returns:
        (rerun_prompt_ids, rerun_agent_ids) — IDs of changed/new configs to re-run.
    """
    from model_hub.services.column_service import create_experiment_column

    experiment_type = experiment.experiment_type
    snapshot_dataset = experiment.snapshot_dataset
    organization = organization or experiment.dataset.organization
    workspace = workspace or experiment.dataset.workspace
    _validate_voice_prompt_references(new_entries, organization, workspace)

    # Build ID maps for existing configs
    old_epcs = ExperimentPromptConfig.objects.filter(
        experiment_dataset__experiment=experiment,
        experiment_dataset__deleted=False,
    ).select_related("experiment_dataset")
    old_epc_by_id = {str(epc.id): epc for epc in old_epcs}

    old_eac_by_id = {}
    if experiment_type == "llm":
        old_eacs = ExperimentAgentConfig.objects.filter(
            experiment_dataset__experiment=experiment,
            experiment_dataset__deleted=False,
        ).select_related("experiment_dataset")
        old_eac_by_id = {str(eac.id): eac for eac in old_eacs}

    if append_only and any(entry.get("id") for entry in new_entries):
        raise ValueError("Append-only updates cannot modify existing configs.")
    seen_epc_ids = set(old_epc_by_id) if append_only else set()
    seen_eac_ids = set(old_eac_by_id) if append_only else set()
    rerun_prompt_ids = []
    rerun_agent_ids = []

    # Compute next order value for new configs
    max_order = max((epc.order for epc in old_epcs), default=-1) + 1
    if experiment_type == "llm":
        max_order = max(
            max_order,
            max((eac.order for eac in old_eac_by_id.values()), default=-1) + 1,
        )
    order = max_order

    for entry in new_entries:
        is_agent = bool(entry.get("agent_id")) and bool(entry.get("agent_version"))
        entry_id = str(entry["id"]) if entry.get("id") else None

        if is_agent and experiment_type == "llm":
            if entry_id and entry_id in old_eac_by_id:
                # EXISTING agent — check for changes
                eac = old_eac_by_id[entry_id]
                seen_eac_ids.add(entry_id)
                changed = str(eac.graph_id) != str(entry["agent_id"]) or str(
                    eac.graph_version_id
                ) != str(entry["agent_version"])
                if changed:
                    gv = resolve_agent_version(
                        experiment.dataset_id,
                        entry["agent_id"],
                        entry["agent_version"],
                    )

                    eac.graph_id = entry["agent_id"]
                    eac.graph_version_id = entry["agent_version"]
                    new_name = (
                        entry.get("name") or f"{gv.graph.name} v{gv.version_number}"
                    )
                    eac.name = new_name
                    eac.experiment_dataset.name = new_name
                    eac.experiment_dataset.save(update_fields=["name"])
                    eac.save()
                    # Native admission plans synchronously. Materialize the new
                    # version now using the classic helper, before eval setup
                    # and staging; retain old columns/links and their receipts.
                    from model_hub.views.experiment_runner import ExperimentRunner

                    eac = ExperimentAgentConfig.objects.select_related(
                        "experiment_dataset",
                        "graph_version",
                        "graph_version__graph",
                    ).get(id=eac.id)
                    ExperimentRunner.create_agent_output_columns(
                        eac, str(experiment.snapshot_dataset_id)
                    )
                    rerun_agent_ids.append(entry_id)
            else:
                # NEW agent → create EDT + EAC + output columns
                from model_hub.views.experiment_runner import ExperimentRunner

                gv = resolve_agent_version(
                    experiment.dataset_id,
                    entry["agent_id"],
                    entry["agent_version"],
                )
                agent_name = (
                    entry.get("name") or f"{gv.graph.name} v{gv.version_number}"
                )
                edt = ExperimentDatasetTable.objects.create(
                    name=agent_name,
                    experiment=experiment,
                    status=StatusType.NOT_STARTED.value,
                )
                eac = ExperimentAgentConfig.objects.create(
                    experiment_dataset=edt,
                    graph_id=entry["agent_id"],
                    graph_version_id=entry["agent_version"],
                    name=agent_name,
                    order=order,
                )

                # Pre-create agent output columns (idempotent) so FE
                # can render them + eval columns on the first poll.
                # Reload EAC with required relations for the utility.
                eac = ExperimentAgentConfig.objects.select_related(
                    "experiment_dataset",
                    "graph_version",
                    "graph_version__graph",
                ).get(id=eac.id)
                ExperimentRunner.create_agent_output_columns(
                    eac, str(experiment.snapshot_dataset_id)
                )

                seen_eac_ids.add(str(eac.id))
                rerun_agent_ids.append(str(eac.id))
                order += 1

        elif not is_agent:
            # Prompt entry
            model_spec = entry.get("model")
            model_params = entry.get("model_params", {})
            configuration = entry.get("configuration", {})
            output_format = entry.get("output_format", "string")
            messages = entry.get("messages")
            # Remap source column UUIDs → snapshot column UUIDs in messages
            if messages and snapshot_dataset:
                from model_hub.views.utils.utils import update_column_id

                snapshot_cols = (
                    Column.objects.filter(dataset=snapshot_dataset, deleted=False)
                    .exclude(source_id__isnull=True)
                    .exclude(source_id="")
                )
                col_id_str_mapping = {
                    col.source_id: str(col.id) for col in snapshot_cols
                }
                if col_id_str_mapping:
                    messages = [
                        update_column_id(dict(msg), col_id_str_mapping)
                        for msg in messages
                    ]
            voice_input_column_id = entry.get("voice_input_column_id")
            prompt_entry_name = entry.get("name", "")

            prompt_template = None
            prompt_version = None
            if experiment_type == "llm" and entry.get("prompt_id"):
                stored_epc = old_epc_by_id.get(entry_id) if entry_id else None
                unchanged_prompt = (
                    stored_epc is not None
                    and str(stored_epc.prompt_template_id) == str(entry["prompt_id"])
                    and str(stored_epc.prompt_version_id or "")
                    == str(entry.get("prompt_version") or "")
                )
                if unchanged_prompt and stored_epc is not None:
                    prompt_template = stored_epc.prompt_template
                    prompt_version = stored_epc.prompt_version
                else:
                    effective_workspace = workspace or getattr(
                        experiment.dataset, "workspace", None
                    )
                    prompt_template = (
                        _scoped_prompt_template_queryset(
                            organization,
                            request=request,
                            workspace=effective_workspace,
                        )
                        .filter(id=entry["prompt_id"])
                        .first()
                    )
                    if prompt_template is None:
                        raise ValueError(f"Prompt {entry['prompt_id']} not found.")
                    prompt_version_id = entry.get("prompt_version")
                    if prompt_version_id:
                        prompt_version = (
                            _scoped_prompt_version_queryset(
                                organization,
                                request=request,
                                workspace=effective_workspace,
                            )
                            .filter(
                                id=prompt_version_id,
                                original_template=prompt_template,
                            )
                            .first()
                        )
                        if prompt_version is None:
                            raise ValueError(
                                f"PromptVersion {prompt_version_id} not found."
                            )
                if prompt_version and prompt_version.is_draft:
                    raise ValueError(
                        f"Prompt '{prompt_template.name if prompt_template else ''} {prompt_version.template_version}' is in draft state and cannot be used in experiments."
                    )

            voice_input_column = None
            if voice_input_column_id and snapshot_dataset:
                voice_input_column = Column.objects.filter(
                    id=voice_input_column_id,
                    dataset=snapshot_dataset,
                    deleted=False,
                ).first()

            if entry_id and entry_id in old_epc_by_id:
                # EXISTING prompt config — matched by ID
                epc = old_epc_by_id[entry_id]
                seen_epc_ids.add(entry_id)

                # Use existing values, override with incoming
                model_name = epc.model
                model_display_name = epc.model_display_name
                model_config = epc.model_config or {}
                per_model_params = epc.model_params or {}

                if model_spec is not None:
                    model_name, model_display_name, model_config = parse_model_spec(
                        model_spec
                    )
                    per_model_params = model_params

                if _has_prompt_config_changed(
                    epc,
                    entry,
                    model_name,
                    model_config,
                    per_model_params,
                    configuration,
                    output_format,
                    messages,
                    voice_input_column,
                ):
                    _update_epc_fields(
                        epc,
                        entry,
                        model_name,
                        model_display_name,
                        model_config,
                        per_model_params,
                        configuration,
                        output_format,
                        messages,
                        voice_input_column,
                        prompt_template,
                        prompt_version,
                    )
                    rerun_prompt_ids.append(entry_id)
            else:
                # NEW prompt — one entry = one EDT + one EPC
                model_name, model_display_name, model_config = parse_model_spec(
                    model_spec
                )

                if prompt_entry_name:
                    edt_name = f"{prompt_entry_name}-{model_name}"
                else:
                    edt_name = model_name

                edt = ExperimentDatasetTable.objects.create(
                    name=edt_name,
                    experiment=experiment,
                    status=StatusType.NOT_STARTED.value,
                )
                epc = ExperimentPromptConfig.objects.create(
                    experiment_dataset=edt,
                    prompt_template=prompt_template,
                    prompt_version=prompt_version,
                    name=edt_name,
                    model=model_name,
                    model_display_name=model_display_name,
                    model_config=model_config,
                    model_params=model_params,
                    configuration=configuration,
                    output_format=output_format,
                    order=order,
                    messages=messages,
                    voice_input_column=voice_input_column,
                )

                # Pre-create prompt output column (same as POST)
                col, _ = create_experiment_column(
                    dataset=snapshot_dataset,
                    source_id=edt.id,
                    name=edt_name,
                    output_format=output_format,
                    response_format=(
                        model_config.get("response_format") if model_config else None
                    ),
                    status=StatusType.NOT_STARTED.value,
                )
                edt.columns.add(col)

                seen_epc_ids.add(str(epc.id))
                rerun_prompt_ids.append(str(epc.id))
                order += 1

    # Soft-delete REMOVED prompt configs
    for epc_id, epc in old_epc_by_id.items():
        if epc_id not in seen_epc_ids:
            _soft_delete_edt_and_columns(epc.experiment_dataset)

    # Soft-delete REMOVED agent configs (LLM only)
    for eac_id, eac in old_eac_by_id.items():
        if eac_id not in seen_eac_ids:
            _soft_delete_edt_and_columns(eac.experiment_dataset)

    return rerun_prompt_ids, rerun_agent_ids


def _has_eval_changed(
    metric,
    entry,
    translated_mapping,
    normalized_config=None,
    pin=PIN_UNSET,
    weights=WEIGHTS_UNSET,
    template=None,
):
    """Check if any field on an eval metric has changed.

    ``pin`` is the entry's resolved version pin (``PIN_UNSET`` when the
    entry states none, which keeps the stored pin). ``weights`` is the
    entry's composite child weights, with the same rule.
    """
    if pin is not PIN_UNSET and str(getattr(pin, "id", "") or "") != str(
        metric.pinned_version_id or ""
    ):
        return True
    old_mapping = (metric.config or {}).get("mapping", {})
    old_config_inner = (metric.config or {}).get("config", {})
    old_params = (metric.config or {}).get("params") or {}
    incoming_cfg = (
        normalized_config
        if normalized_config is not None
        else (entry.get("config") or {})
    )
    new_config_inner = incoming_cfg.get("config", {})
    new_params = incoming_cfg.get("params") or {}

    if str(metric.template_id) != str(entry["template_id"]):
        return True
    if json.dumps(old_mapping, sort_keys=True) != json.dumps(
        translated_mapping, sort_keys=True
    ):
        return True
    if json.dumps(old_config_inner, sort_keys=True) != json.dumps(
        new_config_inner, sort_keys=True
    ):
        return True
    if json.dumps(old_params, sort_keys=True) != json.dumps(new_params, sort_keys=True):
        return True
    if _choice_score_override(metric.config) != _choice_score_override(
        entry.get("config")
    ):
        return True
    incoming_model = entry.get("model") or ""
    stored_model = metric.model or ""
    if template is not None:
        resolved_pin = metric.pinned_version if pin is PIN_UNSET else pin
        if binding_model(stored_model, metric.template, metric.pinned_version) != (
            binding_model(incoming_model, template, resolved_pin)
        ):
            return True
    elif stored_model != incoming_model:
        return True
    if bool(metric.error_localizer) != bool(entry.get("error_localizer", False)):
        return True
    if weights is not WEIGHTS_UNSET and weights != metric_weight_overrides(metric):
        return True
    if str(metric.kb_id or "") != str(entry.get("kb_id") or ""):
        return True
    if metric.name != entry.get("name", ""):
        return True
    return False


# Marks a reference-column evaluation score (cell value_infos) and its column
# (Column.metadata) as scored by the evaluation before an in-place edit.
SCORED_BEFORE_EDIT = "scored_before_edit"


def _with_scored_before_edit(value_infos):
    """value_infos with the mark, as the JSON text the scoring writers store."""
    if isinstance(value_infos, str):
        try:
            value_infos = json.loads(value_infos)
        except json.JSONDecodeError:
            value_infos = {}
    infos = value_infos if isinstance(value_infos, dict) else {}
    return json.dumps({**infos, SCORED_BEFORE_EDIT: True})


def _mark_reference_scores_before_edit(experiment, metric):
    """Mark the reference column's scores of an evaluation edited in place.

    The edit keeps the metric id, so the reference column and its scores stay
    and are not scored again. Each settled cell gets the mark in value_infos;
    a later scoring of the cell writes value_infos again and drops it.
    """
    if not experiment.column_id or not experiment.snapshot_dataset_id:
        return
    columns = list(
        Column.no_workspace_objects.filter(
            dataset_id=experiment.snapshot_dataset_id,
            source=SourceChoices.EVALUATION.value,
            source_id=str(metric.id),
            deleted=False,
        )
    )
    for column in columns:
        cells = list(
            Cell.no_workspace_objects.filter(
                column=column,
                deleted=False,
                status__in=[CellStatus.PASS.value, CellStatus.ERROR.value],
            ).only("id", "value_infos")
        )
        if not cells:
            continue
        for cell in cells:
            cell.value_infos = _with_scored_before_edit(cell.value_infos)
        # One statement per thousand cells, not one per cell.
        Cell.no_workspace_objects.bulk_update(cells, ["value_infos"], batch_size=1000)
        Column.no_workspace_objects.filter(id=column.id).update(
            metadata={**(column.metadata or {}), SCORED_BEFORE_EDIT: True}
        )


def _reference_columns_scored_before_edit(columns):
    """Ids of marked columns that still hold a cell scored before the edit."""
    from django.db.models import TextField
    from django.db.models.functions import Cast

    marked = [
        column.id
        for column in columns
        if (column.metadata or {}).get(SCORED_BEFORE_EDIT) is True
    ]
    if not marked:
        return set()
    return {
        str(column_id)
        for column_id in Cell.no_workspace_objects.filter(
            column_id__in=marked, deleted=False
        )
        # A cell running again is no longer a score from before the edit.
        .exclude(status=CellStatus.RUNNING.value)
        .annotate(infos_text=Cast("value_infos", output_field=TextField()))
        .filter(infos_text__contains=SCORED_BEFORE_EDIT)
        .values_list("column_id", flat=True)
        .distinct()
    }


def _diff_and_update_evals(
    experiment,
    new_eval_entries,
    organization,
    user,
    workspace=None,
    resolved=None,
    *,
    save_only=False,
):
    """Diff old vs new eval configs using ID-based matching.

    For each entry in new_eval_entries:
    - Has id → EXISTING metric: compare fields, update in-place if changed
    - No id → NEW metric: create via _create_eval_metrics_inline
    - Old IDs not in update → REMOVED: soft-delete columns, remove from M2M

    ``resolved`` comes from ``_resolve_experiment_eval_entries`` before the
    caller's writes, or is resolved here before any metric is written. Scope
    validation runs first, then pins resolve from workspace-accessible templates.

    New/changed template_id and kb_id values require current scope. An unchanged
    stored template and pin are kept even if template access was revoked; a pin
    change requires current template access and a version belonging to it.
    Unchanged kb_id values still require organization ownership on every write.
    Each entry replaces its config and pin; an entry naming no pin uses the
    template default (None), and pin changes count in change detection.

    Updates the experiment's M2M relationship and returns changed eval IDs.
    With save_only=True, defer column creation and all cell resets to a later
    explicit execution. Removing a metric hides its columns, not its receipts.
    """
    old_metrics = list(experiment.user_eval_template_ids.all())
    old_by_id = {str(m.id): m for m in old_metrics}

    # Build column_mapping for translating incoming mapping UUIDs
    column_mapping = _build_column_mapping_from_snapshot(experiment.snapshot_dataset)

    keep_ids = []
    rerun_ids = []
    seen_ids = set()

    # Validate scope, then resolve every pin before any metric is written.
    if resolved is None:
        resolved = _resolve_experiment_eval_entries(
            new_eval_entries, organization, workspace, existing_metrics=old_by_id
        )
    else:
        # Pre-resolved callers must still verify KB ownership on every write.
        _require_eval_metric_entries(
            new_eval_entries, organization, workspace, existing_metrics=old_by_id
        )

    for entry, (template, pin) in zip(new_eval_entries, resolved, strict=True):
        entry_id = str(entry["id"]) if entry.get("id") else None

        if entry_id and entry_id in old_by_id:
            # EXISTING metric — check for changes
            metric = old_by_id[entry_id]
            seen_ids.add(entry_id)
            keep_ids.append(metric.id)

            incoming_mapping = _translate_eval_mapping(
                (entry.get("config") or {}).get("mapping", {}), column_mapping
            )
            _validate_eval_metric_mapping(
                template, {**(entry.get("config") or {}), "mapping": incoming_mapping}
            )
            if _stored_eval_params_unchanged(metric, entry):
                normalized_config = _with_default_reason_column(entry["config"])
            else:
                normalized_config = normalize_eval_runtime_config(
                    template.config, _with_default_reason_column(entry["config"])
                )
            normalized_config["mapping"] = incoming_mapping

            # Omitting a pin preserves it on the same template and clears it on template move.
            if pin is PIN_UNSET:
                pin = (
                    metric.pinned_version
                    if str(metric.template_id) == str(entry["template_id"])
                    else None
                )

            weights = edited_weight_overrides(entry, template, metric)
            normalized_config = with_weight_overrides(normalized_config, weights)

            if _has_eval_changed(
                metric,
                entry,
                incoming_mapping,
                normalized_config=normalized_config,
                pin=pin,
                weights=weights,
                template=template,
            ):
                # A new name alone changes no score.
                scores_change = _has_eval_changed(
                    metric,
                    {**entry, "name": metric.name},
                    incoming_mapping,
                    normalized_config=normalized_config,
                    pin=pin,
                    weights=weights,
                    template=template,
                )
                # Update in-place — same metric ID → same column source_ids → no duplicates
                new_config = pinned_config(normalized_config, pin)
                metric.name = entry["name"]
                if str(metric.template_id) != str(entry["template_id"]):
                    metric.pinned_version = None
                metric.template_id = entry["template_id"]
                metric.config = new_config
                metric.model = binding_model(entry.get("model"), template, pin)
                metric.error_localizer = entry.get("error_localizer", False)
                metric.kb_id = entry.get("kb_id")
                metric.pinned_version = pin
                metric.composite_weight_overrides = (
                    None if weights is WEIGHTS_UNSET else weights
                )
                metric.save()
                rerun_ids.append(entry_id)
                # The reference column is not scored again on an edit: its
                # scores say they are from before it.
                if scores_change:
                    _mark_reference_scores_before_edit(experiment, metric)
        else:
            # NEW metric — create and pre-create eval columns
            metrics = _create_eval_metrics_inline(
                [entry],
                experiment,
                experiment.snapshot_dataset,
                organization,
                user,
                column_mapping=column_mapping,
                workspace=workspace,
                resolved=[(template, pin)],
            )
            new_metric = metrics[0]
            seen_ids.add(str(new_metric.id))
            keep_ids.append(new_metric.id)
            rerun_ids.append(str(new_metric.id))

    # Update M2M before pre-creating columns (empty_or_create_evals_column reads M2M)
    experiment.user_eval_template_ids.set(keep_ids)

    # Save-only edits persist metric changes without starting or resetting cells.
    # Defer new column metadata to explicit execution, which selects the HTTP
    # rows to reset; the dispatch-oriented helper touches every source's cells.
    if rerun_ids and not save_only:
        from uuid import UUID as _UUID

        from model_hub.views.experiment_runner import ExperimentRunner

        exp_runner = ExperimentRunner(experiment.id)
        exp_runner.load_experiment()
        exp_runner.empty_or_create_evals_column(
            eval_template_ids=[_UUID(eid) for eid in rerun_ids]
        )

    # Soft-delete columns for REMOVED evals
    removed_metric_ids = [mid for mid in old_by_id if mid not in seen_ids]
    if removed_metric_ids and experiment.snapshot_dataset:
        from django.db.models import Q

        delete_q = Q()
        for mid in removed_metric_ids:
            delete_q |= Q(source_id=mid)
            delete_q |= Q(source_id__endswith=f"-sourceid-{mid}")

        bulk_soft_delete(
            Column.objects.filter(
                delete_q,
                dataset=experiment.snapshot_dataset,
                deleted=False,
            )
        )

    return rerun_ids


class ExperimentListV2APIView(generics.ListAPIView):
    """V2 experiment list with filtering, search, and pagination."""

    serializer_class = ExperimentListV2Serializer
    permission_classes = [IsAuthenticated]
    pagination_class = ExtendedPageNumberPagination
    filter_backends = [DjangoFilterBackend, SearchFilter, OrderingFilter]
    filterset_class = ExperimentFilter
    search_fields = ["name"]
    ordering_fields = ["created_at", "name"]
    ordering = ["-created_at"]

    @swagger_auto_schema(
        manual_parameters=[
            openapi.Parameter(
                "filter",
                openapi.IN_QUERY,
                type=openapi.TYPE_STRING,
                description=(
                    "One op(field, value) condition, or several in and(...), such as "
                    'and(gte(created_at, "2026-12-01T00:00:00Z"), eq(status, "Completed")). '
                    "Fields: name (eq, in, has_substring), status (eq, in), created_at "
                    "(gt, gte, lt, lte), tag (eq, in), dataset_id (eq)."
                ),
            )
        ]
    )
    def get(self, request, *args, **kwargs):
        return super().get(request, *args, **kwargs)

    def get_queryset(self):
        # opens_in_full_results: the experiment page's own rule, in this query.
        scoped = _filtered_experiment_list(
            self.request, _scoped_experiment_queryset(self.request, listed_only=True)
        )
        return with_full_results(
            with_failed_recorded_runs(
                scoped.select_related("dataset")
                .prefetch_related("user_eval_template_ids")
                .annotate(
                    rerun_waits=rerun_waits(),
                    models_count=Count(
                        "experiment_datasets__prompt_config",
                        filter=Q(experiment_datasets__deleted=False),
                        distinct=True,
                    ),
                    agents_count=Count(
                        "experiment_datasets__agent_config",
                        filter=Q(experiment_datasets__deleted=False),
                        distinct=True,
                    ),
                )
            )
        )


# =============================================================================
# V2 Utility Helpers
# =============================================================================


def experiment_name_exists(name, dataset, exclude_id=None):
    """Check if an experiment name already exists for a dataset."""
    qs = ExperimentsTable.objects.filter(name=name, dataset=dataset, deleted=False)
    if exclude_id:
        qs = qs.exclude(id=exclude_id)
    return qs.exists()


def get_v2_output_format(experiment):
    """Get output_format from ExperimentPromptConfig instead of prompt_config JSON."""
    epc = ExperimentPromptConfig.objects.filter(
        experiment_dataset__experiment=experiment,
        experiment_dataset__deleted=False,
    ).first()
    return epc.output_format if epc else "string"


def _rows_output_format(experiment, is_v2, deadline=None):
    """Experiment-level output format reported by the rows view.

    V2 experiments keep their configs in ExperimentPromptConfig and save the
    deprecated ``prompt_config`` JSON as ``[]``, so reading that JSON reported
    "text" for every V2 experiment and the Data tab never offered Show Diff.
    ``deadline``, when given, is checked before the V2 query.
    """
    if is_v2:
        if deadline is not None:
            deadline.before_query()
        return get_v2_output_format(experiment)
    try:
        return (experiment.prompt_config or [{}])[0].get("output_format", "text")
    except Exception:
        return "text"


def get_working_dataset(experiment):
    """Return snapshot_dataset for V2 experiments."""
    if not experiment.snapshot_dataset:
        raise ValueError(
            f"Experiment {experiment.id} has no snapshot_dataset. "
            "V2 experiments must have a snapshot."
        )
    return experiment.snapshot_dataset


class ExperimentJsonSchemaView(APIView):
    """
    Get JSON schemas and images metadata for columns in an experiment's snapshot dataset.
    Delegates to the shared get_json_column_schemas() function.
    """

    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    @swagger_auto_schema(
        responses={
            200: ExperimentJsonSchemaResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        }
    )
    def get(self, request, experiment_id):
        try:
            from model_hub.views.develop_dataset import get_json_column_schemas

            organization = _request_organization(request)
            experiment = (
                _scoped_experiment_queryset(request, organization)
                .select_related("dataset", "snapshot_dataset")
                .get(id=experiment_id)
            )
            dataset = get_working_dataset(experiment)
            result = get_json_column_schemas(dataset)
            return self._gm.success_response(result)
        except ExperimentsTable.DoesNotExist:
            return self._gm.not_found("Experiment not found")
        except ValueError as e:
            return self._gm.bad_request(str(e))
        except Exception as e:
            logger.exception(
                "Error getting JSON schema for experiment",
                experiment_id=str(experiment_id),
            )
            return self._gm.bad_request(str(e))


class ExperimentDerivedVariablesView(APIView):
    """
    Get derived variables from run prompt columns in an experiment's snapshot dataset.
    Delegates to the existing get_dataset_derived_variables() service function.
    """

    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    @swagger_auto_schema(
        responses={
            200: ExperimentDerivedVariablesResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        }
    )
    def get(self, request, experiment_id):
        try:
            from model_hub.services.derived_variable_service import (
                get_dataset_derived_variables,
            )

            organization = _request_organization(request)
            experiment = (
                _scoped_experiment_queryset(request, organization)
                .select_related("dataset", "snapshot_dataset")
                .get(id=experiment_id)
            )
            dataset = get_working_dataset(experiment)
            result = get_dataset_derived_variables(str(dataset.id), organization)
            return self._gm.success_response(result)
        except ExperimentsTable.DoesNotExist:
            return self._gm.not_found("Experiment not found")
        except ValueError as e:
            return self._gm.bad_request(str(e))
        except Exception as e:
            logger.exception(
                "Error getting derived variables for experiment",
                experiment_id=str(experiment_id),
            )
            return self._gm.bad_request(str(e))


# =============================================================================
# V2 Delete & Re-run Views
# =============================================================================


class ExperimentDeleteV2View(APIView):
    """V2 delete: org-scoped, cancels workflows, cleans up columns & EDTs."""

    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    def delete(self, request):
        try:
            experiment_ids = request.data.get("experiment_ids", [])
            if not experiment_ids:
                return self._gm.bad_request(get_error_message("MISSING_EXP_IDS"))

            organization = _request_organization(request)
            experiments = _scoped_experiment_queryset(request, organization).filter(
                id__in=experiment_ids,
            )

            if not experiments.exists():
                return self._gm.not_found("No experiments found")

            # Cancel running Temporal workflows (best effort)
            from tfc.temporal.experiments import cancel_experiment_workflow

            for exp in experiments:
                try:
                    cancel_experiment_workflow(str(exp.id))
                except Exception:
                    pass

            # A refused variant must roll back the entire selected deletion.
            atomic_ctx = (
                transaction.atomic()
                if isinstance(experiments, QuerySet)
                else contextlib.nullcontext()
            )
            with atomic_ctx:
                for exp in experiments:
                    _delete_base_eval_columns(exp)

                edts = ExperimentDatasetTable.objects.filter(
                    experiment__in=experiments,
                    deleted=False,
                )
                if hasattr(edts, "order_by"):
                    edts = edts.order_by("id")
                for edt in edts:
                    _soft_delete_edt_and_columns(edt)

                # Soft-delete experiments
                updated_count = bulk_soft_delete(experiments)

            return self._gm.success_response(
                {
                    "message": f"{updated_count} experiments deleted successfully",
                    "deleted_count": updated_count,
                }
            )

        except Exception as e:
            logger.exception(f"Error in deleting experiment: {str(e)}")
            return self._gm.bad_request(get_error_message("FAILED_TO_DELETE_EXP"))


class ExperimentRerunV2View(APIView):
    """V2 re-run: org-scoped, uses V2 Temporal workflow.

    No manual workflow cancel needed — Temporal's TERMINATE_IF_RUNNING ID
    reuse policy automatically cancels any running workflow with the same ID.
    Cell reset is handled by the workflow itself (cleanup + setup activities).
    """

    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    @validated_request(
        request_serializer=ExperimentRerunRequestSerializer,
        responses={
            200: ExperimentRerunStartResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    def post(self, request):
        try:
            data = request.validated_data
            experiment_ids = [
                str(experiment_id) for experiment_id in data["experiment_ids"]
            ]
            explicit_concurrency = data.get("max_concurrent_rows")
            max_concurrent_rows = (
                explicit_concurrency if explicit_concurrency is not None else 10
            )
            organization = _request_organization(request)

            experiments = _scoped_experiment_queryset(request, organization).filter(
                id__in=experiment_ids,
            )
            found_experiment_ids = {
                str(experiment_id)
                for experiment_id in experiments.values_list("id", flat=True)
            }
            missing_experiment_ids = set(experiment_ids) - found_experiment_ids
            if missing_experiment_ids:
                return self._gm.not_found("Experiment not found")
            # The whole batch is refused when any member is from before
            # snapshots, before any admission, status write or start.
            refusal = _presnapshot_refusal(
                experiments.filter(snapshot_dataset__isnull=True).exclude(
                    prompt_config=[]
                ),
                experiment_ids,
            )
            if refusal:
                return self._gm.bad_request(refusal)

            from model_hub.models.native_experiment_runs import NativeExperimentSnapshot

            if NativeExperimentSnapshot.objects.filter(
                experiment_id__in=found_experiment_ids
            ).exists():
                native_concurrency = explicit_concurrency
                if native_concurrency is None and not any(
                    "max_concurrency" in (policy or {})
                    for policy in experiments.values_list("run_policy", flat=True)
                ):
                    native_concurrency = 10
                return self._rerun_native_batch(
                    request, found_experiment_ids, native_concurrency
                )

            # Preserve the original unbound legacy batch path.
            # Validate the entire batch's stored targets before any status write.
            target_admission.experiments_admitted(found_experiment_ids, request=request)

            experiments.update(status=StatusType.QUEUED.value)

            from tfc.temporal.experiments import start_experiment_v2_workflow

            run_ids_by_exp: dict[str, str] = {}
            confirmed_experiment_ids = set()
            for experiment in experiments:
                exp_id_str = str(experiment.id)
                try:
                    started_id = start_experiment_v2_workflow(
                        experiment_id=exp_id_str,
                        max_concurrent_rows=max_concurrent_rows,
                    )
                    run_ids_by_exp[exp_id_str] = (
                        started_id
                        if isinstance(started_id, str) and started_id
                        else exp_id_str
                    )
                    if isinstance(started_id, str) and started_id.strip():
                        confirmed_experiment_ids.add(exp_id_str)
                    logger.info(f"Started V2 workflow for experiment {experiment.id}")
                except target_admission.AgentTargetNotQualified:
                    raise
                except Exception as e:
                    run_ids_by_exp[exp_id_str] = exp_id_str
                    logger.exception(
                        f"Failed V2 workflow for experiment {experiment.id}: {e}"
                    )

            if (
                found_experiment_ids
                and confirmed_experiment_ids == found_experiment_ids
            ):
                ordered_run_ids = [
                    run_ids_by_exp.get(exp_id, exp_id) for exp_id in experiment_ids
                ]
                return self._gm.success_response(
                    {
                        "experiment_id": experiment_ids[0] if experiment_ids else None,
                        "run_id": ordered_run_ids[0] if ordered_run_ids else None,
                        "experiment_ids": experiment_ids,
                        "run_ids": ordered_run_ids,
                        "status": StatusType.QUEUED.value,
                        "message": "Re-Run has started for the experiments.",
                    }
                )

        except target_admission.AgentTargetNotQualified as error:
            return target_admission.refusal_response(error)
        except Exception as e:
            logger.exception(f"Error in re-run experiment: {str(e)}")

        # An unconfirmed batch does not undo any starts already admitted, and
        # a start acknowledgment is not workflow completion. Do not retry here.
        return self._gm.internal_server_error_response(
            "Re-run admission was not confirmed for every experiment. "
            "Check execution status before retrying."
        )

    def _rerun_native_batch(self, request, experiment_ids, max_concurrent_rows):
        """Commit each new execution identity before starting any batch member."""
        from model_hub.services.experiment_submit import (
            ActiveBatchRefusal,
            ExecutionKeyConflict,
            admit_submission,
            stage_rerun_batch,
            validate_execution_key,
        )

        if transaction.get_connection().settings_dict.get("ATOMIC_REQUESTS"):
            return Response(
                {
                    "status": False,
                    "type": "about:blank",
                    "code": "service_unavailable",
                    "detail": "Experiment submission requires autocommit.",
                    "message": "Experiment submission requires autocommit.",
                },
                status=503,
            )
        organization = _request_organization(request)
        workspace = request_workspace(request)
        if workspace is None or not request.user.can_write_to_workspace(workspace):
            return Response(
                {
                    "status": False,
                    "type": "about:blank",
                    "code": "permission_denied",
                    "detail": "Workspace write permission is required.",
                    "message": "Workspace write permission is required.",
                },
                status=403,
            )
        data = {
            "experiment_ids": sorted(experiment_ids),
            **(
                {"max_concurrent_rows": max_concurrent_rows}
                if max_concurrent_rows is not None
                else {}
            ),
        }
        try:
            execution_key = validate_execution_key(
                request.headers.get("Idempotency-Key")
            )
            with transaction.atomic():
                scoped = _scoped_experiment_queryset(request, organization).filter(
                    id__in=experiment_ids
                )
                dataset_ids = set(scoped.values_list("dataset_id", flat=True))
                datasets = list(
                    _scoped_dataset_queryset(request, organization)
                    .select_for_update(of=("self",))
                    .filter(pk__in=dataset_ids)
                    .order_by("id")
                )
                experiments = list(
                    scoped.select_for_update(of=("self",)).order_by("id")
                )
                if (
                    len(datasets) != len(dataset_ids)
                    or len(experiments) != len(experiment_ids)
                    or any(
                        experiment.dataset_id not in dataset_ids
                        for experiment in experiments
                    )
                ):
                    return self._gm.not_found("Experiment not found")
                if any(
                    not experiment.snapshot_dataset_id for experiment in experiments
                ):
                    return self._gm.bad_request(
                        "Rerun snapshot experiments separately from legacy experiments without snapshots."
                    )
                target_admission.experiments_admitted(experiment_ids, request=request)
                admissions = stage_rerun_batch(
                    experiments,
                    data,
                    workspace,
                    execution_key=execution_key,
                    actor=request.user,
                )
                from model_hub.services.experiment_submit import state_of

                for experiment in experiments:
                    admission_id = admissions[str(experiment.id)]
                    if (
                        http_source_ids(experiment)
                        and state_of(experiment).get("admission_id") == admission_id
                    ):
                        bind_http_submission(
                            experiment, admission_id, retry=True, actor=request.user
                        )
        except target_admission.AgentTargetNotQualified as error:
            return target_admission.refusal_response(error)
        except ExecutionKeyConflict as error:
            return Response(
                {
                    "status": False,
                    "type": "about:blank",
                    "code": "execution_key_conflict",
                    "detail": str(error),
                    "message": str(error),
                },
                status=409,
            )
        except ActiveBatchRefusal as error:
            return self._rerun_batch_after_reruns(
                request, experiments, data, execution_key
            ) or self._gm.bad_request(str(error))
        except ValueError as error:
            return self._gm.bad_request(str(error))

        # All intents now exist. Continue admitting independent members after an
        # ambiguous start, and preserve their common cohort for the next retry.
        from model_hub.services.experiment_submit import SubmissionCancelled

        unconfirmed = False
        cancelled_ids = []
        for experiment in experiments:
            try:
                admit_submission(str(experiment.id), admissions[str(experiment.id)])
            except SubmissionCancelled:
                cancelled_ids.append(str(experiment.id))
            except target_admission.AgentTargetNotQualified as error:
                return target_admission.refusal_response(error)
            except Exception as error:  # noqa: BLE001
                unconfirmed = True
                logger.warning(
                    "Rerun admission unconfirmed",
                    experiment_id=str(experiment.id),
                    error_type=type(error).__name__,
                )
        if unconfirmed:
            msg = "Rerun admission is unconfirmed. Retry the same experiment batch."
            return Response(
                {
                    "status": False,
                    "type": "about:blank",
                    "code": "experiment_admission_unconfirmed",
                    "detail": msg,
                    "message": msg,
                },
                status=503,
            )
        if cancelled_ids:
            msg = "Stopped batch members were not restarted."
            return Response(
                {
                    "status": False,
                    "type": "about:blank",
                    "code": "experiment_admission_cancelled",
                    "detail": msg,
                    "message": msg,
                    "experiment_ids": cancelled_ids,
                },
                status=409,
            )
        return self._gm.success_response("Re-Run has started for the experiments.")

    def _rerun_batch_after_reruns(self, request, experiments, data, execution_key):
        """Accept a full rerun now and start each member when its rerun has ended.

        None when a member cannot wait and the refusal stands: its own run is
        going, which a full rerun would repeat, it was stopped, its HTTP source
        is sent again only on request, or the request has an Idempotency-Key.
        """
        from model_hub.services.experiment_submit import (
            only_a_rerun_is_going,
            run_is_going,
        )

        if execution_key is not None or any(
            experiment.status == StatusType.CANCELLED.value
            or http_source_ids(experiment)
            or (run_is_going(experiment) and not only_a_rerun_is_going(experiment))
            for experiment in experiments
        ):
            return None
        full_rerun = {"full_rerun": True}
        if "max_concurrent_rows" in data:
            full_rerun["max_concurrent_rows"] = data["max_concurrent_rows"]
        try:
            run_ids = [
                queue_waiting_rerun(
                    experiment,
                    full_rerun,
                    workspace=request_workspace(request),
                    user=request.user,
                )
                for experiment in experiments
            ]
        except Exception:
            # Sent again, the request joins the members that wait already.
            logger.exception("waiting_rerun_not_started")
            return self._gm.internal_server_error_response(RERUN_NOT_STARTED)
        experiment_ids = [str(experiment.id) for experiment in experiments]
        return self._gm.success_response(
            {
                "experiment_id": experiment_ids[0],
                "run_id": run_ids[0],
                "experiment_ids": experiment_ids,
                "run_ids": run_ids,
                "status": StatusType.QUEUED.value,
                "message": RERUN_WAITS_FOR_RUN,
            }
        )


def _bound_runs(experiment, ids):
    """{run id: variant id} for this experiment's live native runs in ``ids``."""
    from model_hub.models.native_experiment_runs import NativeRunBinding

    return {
        str(run_id): str(variant_id)
        for run_id, variant_id in NativeRunBinding.objects.filter(
            run_id__in=ids,
            snapshot__experiment_id=experiment.id,
            run__deleted=False,
            run__experiment_id=experiment.id,
            variant__experiment_id=experiment.id,
            variant__deleted=False,
        ).values_list("run_id", "variant_id")
    }


def _run_ids_as_variant_ids(experiment, source_ids):
    """Name each native run in ``source_ids`` by its variant (EDT) instead.

    The experiments page reruns a run by the Results catalog's ``run_id``;
    every rerun path below selects variants. Only a live run bound to a live
    variant of this experiment is translated (as ``_resolve_result_cells``
    does for cells); EDT IDs and unknown IDs pass through unchanged.
    """
    ids = [str(source_id) for source_id in source_ids]
    if not ids:
        return ids
    variant_of = _bound_runs(experiment, ids)
    return list(dict.fromkeys(variant_of.get(value, value) for value in ids))


#: The answer, and each reset cell's reason, when an evaluation-only rerun
#: (Run evaluations, or an evaluation saved with a re-score) can't start.
EVAL_RERUN_NOT_STARTED = "Scoring couldn't be started. Run the evaluation again."
NO_EVAL_COLUMNS_FOUND = "No eval columns found for the specified metrics."
RERUN_NOT_STARTED = "The rerun couldn't be started. Try again."
#: The answer to a rerun that starts when the run that is going has ended.
RERUN_WAITS_FOR_RUN = (
    "This experiment is still running. The rerun starts when it finishes."
)
#: The answer to Run evaluations, and to Update Evaluation with a re-score,
#: while a run of the experiment is going that they can't wait for.
EXPERIMENT_STILL_RUNNING = (
    "This experiment is still running. Stop it, or wait for it to finish, "
    "then run evaluations again."
)
#: Evaluations of an HTTP endpoint's output are scored only when a row is
#: sent; an evaluation-only rerun can't score them, so it is not started.
HTTP_EVALUATOR_RERUN_REFUSAL = (
    "Nothing was started. This experiment calls an HTTP endpoint, so a row is "
    "scored only when it is sent again. Retry failed rows from the Data tab "
    "or a failed output cell; to score every row, create a new experiment."
)


def _evaluator_rerun_of_http_output(experiment, data):
    """Whether this rerun would score an HTTP source's evaluations without
    sending any row: Run evaluations (evaluation ids), or a retry on an
    evaluation cell of an HTTP source's output. A request that names a source,
    or any cell that is not an evaluation cell, keeps the paths below and
    their own checks.
    """
    if data.get("source_ids"):
        return False
    column_ids = {str(cell["column_id"]) for cell in data.get("cells", [])}
    if column_ids:
        sources = http_source_ids(experiment)
        evaluation_source_ids = list(
            Column.objects.filter(
                id__in=column_ids,
                dataset_id=experiment.snapshot_dataset_id,
                source__in=[
                    SourceChoices.EXPERIMENT_EVALUATION.value,
                    SourceChoices.EXPERIMENT_EVALUATION_TAGS.value,
                ],
                deleted=False,
            ).values_list("source_id", flat=True)
        )
        if len(evaluation_source_ids) != len(column_ids):
            return False
        return any(
            (source_id or "").startswith(f"{http_id}-")
            for source_id in evaluation_source_ids
            for http_id in sources
        )
    return bool(data.get("user_eval_metric_ids"))


def _still_running_answer(data, error):
    """The running sentence for an evaluation-only rerun that the native
    path refused because a run is going; None for anything else, which keeps
    its own answer. Cell retries keep theirs too.
    """
    from model_hub.services.experiment_submit import (
        ACTIVE_SUBSET_REFUSAL,
        BOUND_EXECUTION_REFUSAL,
    )

    if (
        not data.get("user_eval_metric_ids")
        or data.get("cells")
        or data.get("evaluator_version_ids")
    ):
        return None
    if str(error) in (ACTIVE_SUBSET_REFUSAL, BOUND_EXECUTION_REFUSAL):
        return GeneralMethods().bad_request(EXPERIMENT_STILL_RUNNING)
    return None


def _release_unstarted_eval_rerun(
    experiment, status_before, snapshot_dataset_id, eval_column_ids, metric_ids
):
    """Leave nothing running when an evaluation-only rerun never started.

    As a Stop's cleanup does: the cells marked running for it, and their
    reason cells (column setup marks those too), become errors that say so;
    its running columns become failed; the experiment gets back the status it
    had before.
    """
    reason_source_ids = [
        f"{column_id}-sourceid-{metric_id}"
        for column_id in eval_column_ids
        for metric_id in metric_ids
    ]
    reason_column_ids = list(
        Column.objects.filter(
            dataset_id=snapshot_dataset_id,
            source=SourceChoices.EVALUATION_REASON.value,
            source_id__in=reason_source_ids,
            deleted=False,
        ).values_list("id", flat=True)
    )
    column_ids = [*eval_column_ids, *reason_column_ids]
    Cell.objects.filter(
        column_id__in=column_ids,
        dataset_id=snapshot_dataset_id,
        status=CellStatus.RUNNING.value,
        deleted=False,
    ).update(
        status=CellStatus.ERROR.value,
        value=EVAL_RERUN_NOT_STARTED,
        value_infos={"reason": EVAL_RERUN_NOT_STARTED},
    )
    Column.objects.filter(id__in=column_ids, status=StatusType.RUNNING.value).update(
        status=StatusType.FAILED.value
    )
    ExperimentsTable.objects.filter(
        id=experiment.id, status=StatusType.RUNNING.value
    ).update(status=status_before)


def _evals_without_columns(experiment, metric_ids):
    """The evaluations no run has set up columns for yet."""
    return [
        mid
        for mid in metric_ids
        if not Column.objects.filter(
            Q(source_id__endswith=f"-sourceid-{mid}") | Q(source_id=mid),
            dataset_id=experiment.snapshot_dataset_id,
            deleted=False,
        ).exists()
    ]


def start_classic_eval_rerun(experiment, metric_ids, data, *, rerun_id=None):
    """Score the experiment's stored outputs again with these evaluations.

    The answer is the endpoint's. ``rerun_id`` names the rerun when the caller
    may ask for it twice (WaitThenRerunWorkflow).
    """
    gm = GeneralMethods()
    snapshot_dataset_id = str(experiment.snapshot_dataset_id)
    failed_only = data.get("failed_only", False)

    # An evaluation added without a run (Add evaluation without Run, or a
    # group applied while a run was going) has no columns yet: set them up, as
    # Run evaluations does.
    without_columns = _evals_without_columns(experiment, metric_ids)
    if without_columns:
        from model_hub.views.experiment_runner import ExperimentRunner

        runner = ExperimentRunner(experiment_id=experiment.id)
        runner.load_experiment()
        runner.empty_or_create_evals_column(eval_template_ids=without_columns)
        # The workflow below scores them: the evaluation sweeper, which
        # takes waiting evaluations, must not as well.
        experiment.user_eval_template_ids.filter(id__in=without_columns).update(
            status=StatusType.RUNNING.value
        )

    edt_ids = [
        str(eid)
        for eid in ExperimentDatasetTable.objects.filter(
            experiment=experiment,
        ).values_list("id", flat=True)
    ]

    # Per-EDT source_id is "{edt_id}-{col_id}-sourceid-{metric_id}",
    # so match by prefix+suffix rather than exact equality.
    per_edt_q = Q()
    for eid in edt_ids:
        for mid in metric_ids:
            per_edt_q |= Q(
                source_id__startswith=eid,
                source_id__endswith=f"-sourceid-{mid}",
            )

    eval_col_q = (
        per_edt_q
        & Q(
            source__in=[
                SourceChoices.EXPERIMENT_EVALUATION.value,
                SourceChoices.EXPERIMENT_EVALUATION_TAGS.value,
            ]
        )
    ) | Q(
        source_id__in=metric_ids,
        source__in=[
            SourceChoices.EVALUATION.value,
            SourceChoices.EVALUATION_TAGS.value,
        ],
    )
    eval_column_ids = list(
        Column.objects.filter(
            eval_col_q,
            dataset_id=snapshot_dataset_id,
            deleted=False,
        ).values_list("id", flat=True)
    )

    if not eval_column_ids:
        return gm.bad_request(NO_EVAL_COLUMNS_FOUND)

    # Resolve target cells before mutating columns/cells so overwrite
    # confirmation can refuse cleanly with zero writes, and archive
    # earlier scores before clearing current values.
    cell_filter = Q(
        column_id__in=eval_column_ids,
        dataset_id=snapshot_dataset_id,
    )
    if failed_only:
        cell_filter &= Q(status=CellStatus.ERROR.value)

    from model_hub.services.rescore_preview import (
        archive_cell_score,
        build_overwrite_confirmation_refusal,
        has_existing_score,
        needs_overwrite_confirmation,
    )

    target_cells = list(Cell.objects.filter(cell_filter))
    if needs_overwrite_confirmation(
        target_cells, confirm_overwrite=data.get("confirm_overwrite")
    ):
        existing_count = sum(1 for cell in target_cells if has_existing_score(cell))
        return Response(
            build_overwrite_confirmation_refusal(existing_scores_count=existing_count),
            status=409,
        )

    from model_hub.services.agent_engine_groups import settle_before_reset

    settle_before_reset(Cell.objects.filter(cell_filter))
    row_ids = sorted({str(cell.row_id) for cell in target_cells}) if failed_only else []

    for cell in target_cells:
        cell.value_infos = archive_cell_score(cell)
        cell.status = CellStatus.RUNNING.value
        cell.value = ""

    status_before = experiment.status
    try:
        with results_kept_unless_started(experiment):
            # Set columns and cells to RUNNING
            Column.objects.filter(id__in=eval_column_ids).update(
                status=StatusType.RUNNING.value
            )
            if target_cells:
                Cell.objects.bulk_update(
                    target_cells, ["status", "value", "value_infos"]
                )
            # Start eval-only workflow
            workflow_id = _start_cells_rerun(
                experiment,
                dataset_id=snapshot_dataset_id,
                prompt_config_ids=[],
                agent_config_ids=[],
                row_ids=row_ids,
                failed_only=failed_only,
                eval_template_ids=metric_ids,
                max_concurrent_rows=data.get("max_concurrent_rows", 10),
                eval_only=True,
                edt_ids=[],
                **({"rerun_id": rerun_id} if rerun_id else {}),
            )
    except Exception:
        # The earlier scores are back. The columns set up for a new
        # evaluation must not stay running when nothing will run it.
        logger.exception(
            "eval_only_rerun_not_started",
            experiment_id=str(experiment.id),
        )
        _release_unstarted_eval_rerun(
            experiment,
            status_before,
            snapshot_dataset_id,
            eval_column_ids,
            metric_ids,
        )
        UserEvalMetric.objects.filter(id__in=without_columns).update(
            status=StatusType.INACTIVE.value
        )
        return gm.internal_server_error_response(EVAL_RERUN_NOT_STARTED)

    logger.info(
        "Started eval-only rerun workflow %s for experiment %s",
        workflow_id,
        experiment.id,
    )

    return gm.success_response(
        {"message": "Eval rerun has started.", "workflow_id": workflow_id},
    )


def _rerun_after_going_run(request, experiment, data, execution_key):
    """Accept a rerun now and start it when the going run has ended.

    None when it cannot wait, and the caller's own answer stands: a request
    that names stored results, versions or an Idempotency-Key is answered for
    the state it was written against, an HTTP source is sent again only on
    request, and after a Stop nothing may start on its own.
    """
    cells = data.get("cells", [])
    experiment.refresh_from_db(fields=["status"])
    if (
        execution_key is not None
        or data.get("evaluator_version_ids")
        or any("run_id" in cell or "example_id" in cell for cell in cells)
        or (data.get("user_eval_metric_ids") and data.get("source_ids"))
        or http_source_ids(experiment)
        or experiment.status == StatusType.CANCELLED.value
    ):
        return None

    gm = GeneralMethods()
    row_ids = {str(cell["row_id"]) for cell in cells}
    known_rows = Row.objects.filter(
        id__in=row_ids, dataset_id=experiment.snapshot_dataset_id, deleted=False
    )
    if known_rows.count() != len(row_ids):
        return gm.bad_request("Rows not found in experiment snapshot.")
    if not data.get("user_eval_metric_ids"):
        output_sources = Column.objects.filter(
            id__in=[cell["column_id"] for cell in cells],
            source=SourceChoices.EXPERIMENT.value,
        ).values_list("source_id", flat=True)
        agent_ids = ExperimentAgentConfig.objects.filter(
            experiment_dataset_id__in={*data.get("source_ids", []), *output_sources},
            experiment_dataset__experiment=experiment,
        ).values_list("id", flat=True)
        target_admission.agent_configs_admitted(
            [str(agent_id) for agent_id in agent_ids],
            experiment_id=experiment.id,
            request=request,
            dataset_id=str(experiment.snapshot_dataset_id),
        )
    try:
        workflow_id = queue_waiting_rerun(
            experiment, data, workspace=request_workspace(request), user=request.user
        )
    except Exception:
        logger.exception("waiting_rerun_not_started", experiment_id=str(experiment.id))
        return gm.internal_server_error_response(RERUN_NOT_STARTED)
    return gm.success_response(
        {"message": RERUN_WAITS_FOR_RUN, "workflow_id": workflow_id}
    )


class ExperimentRerunCellsV2View(APIView):
    """Rerun specific cells or columns in a V2 experiment.

    Accepts source_ids (EDT IDs for full column rerun) and/or
    cells ({source_id, row_id} pairs for individual cell rerun).
    Resets affected output cells and dependent eval cells to RUNNING,
    then starts a RerunCellsV2Workflow.
    """

    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    @validated_request(
        request_serializer=ExperimentRerunCellsSerializer,
        responses={
            200: ExperimentWorkflowResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    def post(self, request, experiment_id):
        try:
            organization = _request_organization(request)
            experiment = (
                _scoped_experiment_queryset(request, organization)
                .filter(id=experiment_id)
                .first()
            )
            if not experiment:
                return self._gm.bad_request("Experiment not found.")

            refusal = _presnapshot_refusal([experiment])
            if refusal:
                return self._gm.bad_request(refusal)

            names = [
                str(value) for value in request.validated_data.get("source_ids", [])
            ]
            selected_scoring = bool(
                request.validated_data.get("user_eval_metric_ids")
                and (
                    names
                    or any(
                        "run_id" in cell
                        for cell in request.validated_data.get("cells", [])
                    )
                )
            )
            data = {
                **request.validated_data,
                "source_ids": names
                if selected_scoring
                else (_run_ids_as_variant_ids(experiment, names)),
            }
            if data.get("failed_only") and names:
                # Failed rows only reads the checks of the runs the request named.
                runs: dict[Any, list[Any]] = {}
                for run_id, variant_id in _bound_runs(experiment, names).items():
                    runs.setdefault(variant_id, []).append(run_id)
                if runs:
                    data["source_runs"] = {
                        variant: sorted(ids) for variant, ids in sorted(runs.items())
                    }
            if http_source_ids(experiment) and not selected_scoring:
                if _evaluator_rerun_of_http_output(experiment, data):
                    from model_hub.models.native_experiment_runs import (
                        NativeExperimentSnapshot,
                    )

                    if (
                        data.get("cells")
                        or data.get("failed_only")
                        or not NativeExperimentSnapshot.objects.filter(
                            experiment=experiment
                        ).exists()
                    ):
                        return self._gm.bad_request(HTTP_EVALUATOR_RERUN_REFUSAL)
                else:
                    http_response = self._rerun_http_subset(
                        request, experiment.pk, data
                    )
                    if http_response is not None:
                        return http_response
            source_ids = [str(source_id) for source_id in data.get("source_ids", [])]
            user_eval_metric_ids = [
                str(metric_id) for metric_id in data.get("user_eval_metric_ids", [])
            ]
            refusal = external_execution_refusal(
                user_eval_metric_ids,
                queryset=UserEvalMetric.all_objects.filter(organization=organization),
            )
            if refusal:
                return self._gm.bad_request(refusal)
            if data.get("dry_run"):
                preview, preview_err = self._build_rescore_preview_payload(
                    organization, experiment, data, selected_scoring
                )
                if preview_err is not None:
                    return preview_err
                return self._gm.success_response(preview)
            if data.get("confirm_overwrite") is False:
                from model_hub.services.rescore_preview import (
                    build_overwrite_confirmation_refusal,
                )

                preview, preview_err = self._build_rescore_preview_payload(
                    organization, experiment, data, selected_scoring
                )
                if preview_err is not None:
                    return preview_err
                if preview["existing_scores_count"] > 0:
                    return Response(
                        build_overwrite_confirmation_refusal(
                            existing_scores_count=preview["existing_scores_count"]
                        ),
                        status=409,
                    )
            failed_only = data.get("failed_only", False)

            # Native-bound selected-cell/column/failed-only reruns commit one
            # immutable per-config plan under an optional explicit execution
            # key. Evaluator, graph and unbound requests keep classic paths.
            from model_hub.services.experiment_submit import validate_execution_key

            try:
                execution_key = validate_execution_key(
                    request.headers.get("Idempotency-Key")
                )
            except ValueError as error:
                return self._gm.bad_request(str(error))
            native_response = self._rerun_native_subset(
                request, organization, experiment, data, execution_key
            )
            if native_response is not None:
                return native_response
            if selected_scoring:
                return self._gm.bad_request(
                    "Selected stored-output scoring requires a supported "
                    "native run binding."
                )
            if any("example_id" in cell for cell in data.get("cells", [])):
                return self._gm.bad_request(
                    "Results cells require a native run binding."
                )
            cells = [
                {
                    "column_id": str(cell["column_id"]),
                    "row_id": str(cell["row_id"]),
                }
                for cell in data.get("cells", [])
            ]

            snapshot_dataset_id = str(experiment.snapshot_dataset_id)

            # ── Cell-level rerun (column_id + row_id) ─────────────────
            if cells:
                from tfc.temporal.experiments import start_rerun_cells_v2_workflow

                column_ids = [cell["column_id"] for cell in cells]
                row_ids = list({str(cell["row_id"]) for cell in cells})

                valid_row_ids = {
                    str(row_id)
                    for row_id in Row.objects.filter(
                        id__in=row_ids,
                        dataset_id=snapshot_dataset_id,
                        deleted=False,
                    ).values_list("id", flat=True)
                }
                invalid_row_ids = set(row_ids) - valid_row_ids
                if invalid_row_ids:
                    return self._gm.bad_request(
                        "Rows not found in experiment snapshot."
                    )

                columns = Column.objects.filter(
                    id__in=column_ids,
                    dataset_id=snapshot_dataset_id,
                    deleted=False,
                )
                valid_column_ids = {
                    str(column_id) for column_id in columns.values_list("id", flat=True)
                }
                invalid_column_ids = set(column_ids) - valid_column_ids
                if invalid_column_ids:
                    return self._gm.bad_request(
                        "Columns not found in experiment snapshot."
                    )

                # Determine rerun type from column source
                col = columns.first()
                source = col.source

                if source == SourceChoices.EXPERIMENT.value:
                    # OUTPUT COLUMN → standard rerun (prompt + dependent evals)
                    edt_ids_set = set()
                    for c in columns:
                        if c.source_id:
                            edt_ids_set.add(str(c.source_id))

                    edts = ExperimentDatasetTable.objects.filter(
                        id__in=edt_ids_set, experiment=experiment
                    )
                    epc_ids = [
                        str(edt.prompt_config.id)
                        for edt in edts
                        if hasattr(edt, "prompt_config")
                        and edt.prompt_config is not None
                    ]
                    eac_ids = [
                        str(edt.agent_config.id)
                        for edt in edts
                        if hasattr(edt, "agent_config") and edt.agent_config is not None
                    ]

                    # Validate selected persisted targets before any reset.
                    target_admission.agent_configs_admitted(
                        eac_ids,
                        experiment_id=experiment.id,
                        request=request,
                        dataset_id=snapshot_dataset_id,
                        row_ids=row_ids,
                    )

                    # Find output + dependent eval columns
                    output_col_ids = list(columns.values_list("id", flat=True))
                    eval_col_q = Q()
                    for edt_id in edt_ids_set:
                        eval_col_q |= Q(
                            source_id__startswith=str(edt_id),
                            source_id__contains="-sourceid-",
                        )
                    dep_eval_col_ids = (
                        list(
                            Column.objects.filter(
                                eval_col_q,
                                dataset_id=snapshot_dataset_id,
                                source__in=[
                                    SourceChoices.EXPERIMENT_EVALUATION.value,
                                    SourceChoices.EXPERIMENT_EVALUATION_TAGS.value,
                                ],
                                deleted=False,
                            ).values_list("id", flat=True)
                        )
                        if edt_ids_set
                        else []
                    )

                    all_col_ids = output_col_ids + dep_eval_col_ids

                    eval_metric_ids = [
                        str(m.id) for m in experiment.user_eval_template_ids.all()
                    ]

                    # Reset columns and cells
                    cell_filter = Q(
                        column_id__in=all_col_ids,
                        dataset_id=snapshot_dataset_id,
                        row_id__in=[cell["row_id"] for cell in cells],
                    )
                    if failed_only:
                        cell_filter &= Q(status=CellStatus.ERROR.value)
                    with results_kept_unless_started(experiment):
                        Column.objects.filter(id__in=all_col_ids).update(
                            status=StatusType.RUNNING.value
                        )
                        from model_hub.services.agent_engine_groups import (
                            settle_before_reset,
                        )

                        settle_before_reset(Cell.objects.filter(cell_filter))
                        Cell.objects.filter(cell_filter).update(
                            status=CellStatus.RUNNING.value, value="", value_infos={}
                        )
                        workflow_id = _start_cells_rerun(
                            experiment,
                            dataset_id=snapshot_dataset_id,
                            prompt_config_ids=epc_ids,
                            agent_config_ids=eac_ids,
                            row_ids=row_ids,
                            failed_only=failed_only,
                            eval_template_ids=eval_metric_ids,
                            max_concurrent_rows=data.get("max_concurrent_rows", 10),
                        )

                elif source in (
                    SourceChoices.EXPERIMENT_EVALUATION.value,
                    SourceChoices.EXPERIMENT_EVALUATION_TAGS.value,
                ):
                    # PER-EDT EVAL → eval-only rerun scoped to EDT
                    edt_ids_set = set()
                    metric_ids_set = set()
                    for c in columns:
                        if c.source_id and "-sourceid-" in c.source_id:
                            left, metric_id = c.source_id.split("-sourceid-")
                            # New format: {edt_id}-{col_id}-sourceid-{metric_id}
                            # EDT ID is always the first 36 chars (UUID)
                            edt_id = left[:36]
                            edt_ids_set.add(edt_id)
                            metric_ids_set.add(metric_id)

                    edt_id_strs = list(edt_ids_set)
                    metric_id_strs = list(metric_ids_set)

                    # Find all eval columns for these EDTs + metrics
                    eval_col_q = Q()
                    for eid in edt_id_strs:
                        for mid in metric_id_strs:
                            eval_col_q |= Q(
                                source_id__startswith=eid,
                                source_id__endswith=f"-sourceid-{mid}",
                            )
                    eval_column_ids = (
                        list(
                            Column.objects.filter(
                                eval_col_q,
                                source__in=[
                                    SourceChoices.EXPERIMENT_EVALUATION.value,
                                    SourceChoices.EXPERIMENT_EVALUATION_TAGS.value,
                                ],
                                dataset_id=snapshot_dataset_id,
                                deleted=False,
                            ).values_list("id", flat=True)
                        )
                        if edt_id_strs
                        else []
                    )

                    # Reset columns and cells
                    cell_filter = Q(
                        column_id__in=eval_column_ids,
                        dataset_id=snapshot_dataset_id,
                        row_id__in=[cell["row_id"] for cell in cells],
                    )
                    if failed_only:
                        cell_filter &= Q(status=CellStatus.ERROR.value)
                    with results_kept_unless_started(experiment):
                        Column.objects.filter(id__in=eval_column_ids).update(
                            status=StatusType.RUNNING.value
                        )
                        from model_hub.utils.eval_cell_status import start_eval_rerun

                        start_eval_rerun(Cell.objects.filter(cell_filter))
                        workflow_id = _start_cells_rerun(
                            experiment,
                            dataset_id=snapshot_dataset_id,
                            prompt_config_ids=[],
                            agent_config_ids=[],
                            row_ids=row_ids,
                            failed_only=failed_only,
                            eval_template_ids=metric_id_strs,
                            max_concurrent_rows=data.get("max_concurrent_rows", 10),
                            eval_only=True,
                            edt_ids=edt_id_strs,
                        )

                elif source in (
                    SourceChoices.EVALUATION.value,
                    SourceChoices.EVALUATION_TAGS.value,
                ):
                    # BASE EVAL → eval-only rerun scoped to rows
                    metric_ids_set = set()
                    for c in columns:
                        if c.source_id:
                            metric_ids_set.add(str(c.source_id))
                    metric_id_strs = list(metric_ids_set)

                    # Find base eval columns
                    eval_column_ids = list(
                        Column.objects.filter(
                            source_id__in=metric_id_strs,
                            source__in=[
                                SourceChoices.EVALUATION.value,
                                SourceChoices.EVALUATION_TAGS.value,
                            ],
                            dataset_id=snapshot_dataset_id,
                            deleted=False,
                        ).values_list("id", flat=True)
                    )

                    # Reset only the specific cells
                    cell_filter = Q(
                        column_id__in=eval_column_ids,
                        dataset_id=snapshot_dataset_id,
                        row_id__in=[cell["row_id"] for cell in cells],
                    )
                    if failed_only:
                        cell_filter &= Q(status=CellStatus.ERROR.value)
                    with results_kept_unless_started(experiment):
                        Column.objects.filter(id__in=eval_column_ids).update(
                            status=StatusType.RUNNING.value
                        )
                        from model_hub.utils.eval_cell_status import start_eval_rerun

                        start_eval_rerun(Cell.objects.filter(cell_filter))
                        workflow_id = start_rerun_cells_v2_workflow(
                            experiment_id=str(experiment.id),
                            dataset_id=snapshot_dataset_id,
                            prompt_config_ids=[],
                            agent_config_ids=[],
                            row_ids=row_ids,
                            failed_only=failed_only,
                            eval_template_ids=metric_id_strs,
                            max_concurrent_rows=data.get("max_concurrent_rows", 10),
                            eval_only=True,
                            base_eval_only=True,
                        )

                else:
                    return self._gm.bad_request(
                        f"Unsupported column source for rerun: {source}"
                    )

                return self._gm.success_response(
                    {
                        "message": "Cell rerun has started.",
                        "workflow_id": workflow_id,
                    },
                )

            # ── Eval-only rerun mode (bulk) ───────────────────────────
            if user_eval_metric_ids:
                # Validate metric IDs belong to this experiment
                valid_metric_ids = set(
                    experiment.user_eval_template_ids.filter(
                        id__in=user_eval_metric_ids
                    ).values_list("id", flat=True)
                )
                invalid = set(user_eval_metric_ids) - {str(v) for v in valid_metric_ids}
                if invalid:
                    return self._gm.bad_request(
                        f"Eval metric IDs not found for this experiment: {invalid}"
                    )

                # A run of a bound experiment pinned the outputs it scores: an
                # evaluation-only rerun waits until it has ended. Other
                # experiments score beside the run that is going, each rerun
                # in its own workflow.
                from model_hub.models.native_experiment_runs import (
                    NativeExperimentSnapshot,
                )
                from model_hub.services.experiment_submit import run_is_going

                if NativeExperimentSnapshot.objects.filter(
                    experiment=experiment
                ).exists() and run_is_going(experiment):
                    return _rerun_after_going_run(
                        request, experiment, data, execution_key
                    ) or self._gm.bad_request(EXPERIMENT_STILL_RUNNING)
                return start_classic_eval_rerun(experiment, user_eval_metric_ids, data)

            # ── Standard cell/column rerun mode ───────────────────────
            # Collect all EDT IDs from source_ids and cells
            all_edt_ids = {str(sid) for sid in source_ids}
            # cell-level: map edt_id -> set of row_ids
            cell_row_map = defaultdict(set)
            for cell_spec in cells:
                edt_id = str(cell_spec["source_id"])
                all_edt_ids.add(edt_id)
                cell_row_map[edt_id].add(str(cell_spec["row_id"]))

            # Fetch EDTs and determine EPC/EAC
            edts = ExperimentDatasetTable.objects.filter(
                id__in=all_edt_ids,
                experiment=experiment,
            ).select_related("prompt_config", "agent_config")

            found_edt_ids = set()
            epc_ids = []
            eac_ids = []
            configs_by_edt = defaultdict(list)
            for edt in edts:
                found_edt_ids.add(str(edt.id))
                try:
                    epc_ids.append(str(edt.prompt_config.id))
                    configs_by_edt[str(edt.id)].append(str(edt.prompt_config.id))
                except ExperimentPromptConfig.DoesNotExist:
                    pass
                try:
                    eac_ids.append(str(edt.agent_config.id))
                    configs_by_edt[str(edt.id)].append(str(edt.agent_config.id))
                except ExperimentAgentConfig.DoesNotExist:
                    pass

            missing = all_edt_ids - found_edt_ids
            if missing:
                count = len(missing)
                return self._gm.bad_request(
                    "Nothing was rerun. "
                    + (
                        "One selected run is"
                        if count == 1
                        else f"{count} selected runs are"
                    )
                    + " no longer part of this experiment."
                    " Refresh the page and try again."
                )

            if not epc_ids and not eac_ids:
                return self._gm.bad_request("No valid prompt or agent configs found.")

            # Validate selected persisted targets before any reset.
            target_admission.agent_configs_admitted(
                eac_ids,
                experiment_id=experiment.id,
                request=request,
                dataset_id=snapshot_dataset_id,
            )

            # Build row_ids: union of all specific row_ids from cells
            # If there are source_ids without specific cells (full column reruns),
            # leave row_ids empty so setup activity processes all rows.
            row_ids = []
            has_full_column_reruns = bool(
                {str(sid) for sid in source_ids} - set(cell_row_map.keys())
            )
            if not has_full_column_reruns and cell_row_map:
                for rids in cell_row_map.values():
                    row_ids.extend(rids)

            # Find output columns for affected EDTs
            output_columns = Column.objects.filter(
                source_id__in=[str(eid) for eid in all_edt_ids],
                source=SourceChoices.EXPERIMENT.value,
                dataset_id=snapshot_dataset_id,
            )
            output_column_ids = list(output_columns.values_list("id", flat=True))

            # Find dependent eval columns: "{edt_id}-{output_id}-sourceid-{metric_id}",
            # or "{edt_id}-sourceid-{metric_id}" for earlier tables and tag columns.
            eval_col_q = Q()
            for edt_id_str in all_edt_ids:
                eval_col_q |= Q(
                    source_id__startswith=f"{edt_id_str}-",
                    source_id__contains="-sourceid-",
                )
            eval_columns = Column.objects.filter(
                eval_col_q,
                source__in=[
                    SourceChoices.EXPERIMENT_EVALUATION.value,
                    SourceChoices.EXPERIMENT_EVALUATION_TAGS.value,
                ],
                dataset_id=snapshot_dataset_id,
            )
            eval_column_ids = list(eval_columns.values_list("id", flat=True))

            all_column_ids = output_column_ids + eval_column_ids

            row_ids_by_config = None
            if failed_only and not row_ids:
                from model_hub.services.dataset_failed_filters import rerun_failed_rows

                candidate_rows = list(
                    Row.objects.filter(dataset_id=snapshot_dataset_id, deleted=False)
                    .order_by("order")
                    .values_list("id", flat=True)
                )
                row_ids_by_config = {}
                all_column_ids = []
                for edt_id, config_ids in configs_by_edt.items():
                    outputs = [c.id for c in output_columns if c.source_id == edt_id]
                    evaluations = [
                        c.id
                        for c in eval_columns
                        if (c.source_id or "").startswith(f"{edt_id}-")
                    ]
                    failed_rows = rerun_failed_rows(
                        snapshot_dataset_id, outputs, candidate_rows
                    )
                    # Classic retries also retain failed dependent evaluations.
                    failed_rows.update(
                        str(row_id)
                        for row_id in Cell.objects.filter(
                            column_id__in=evaluations,
                            dataset_id=snapshot_dataset_id,
                            row_id__in=candidate_rows,
                            status=CellStatus.ERROR.value,
                        ).values_list("row_id", flat=True)
                    )
                    selected = [
                        str(row) for row in candidate_rows if str(row) in failed_rows
                    ]
                    for config_id in config_ids:
                        row_ids_by_config[config_id] = selected
                    if selected:
                        row_ids.extend(selected)
                        all_column_ids.extend(outputs + evaluations)
                if not row_ids:
                    return self._gm.success_response(
                        {"message": "No failed rows to rerun."}
                    )
                epc_ids = [key for key in epc_ids if row_ids_by_config[key]]
                eac_ids = [key for key in eac_ids if row_ids_by_config[key]]

            # Get eval template IDs for the workflow
            eval_template_ids = [
                str(eid)
                for eid in experiment.user_eval_template_ids.values_list(
                    "id", flat=True
                )
            ]

            with results_kept_unless_started(experiment):
                # Set columns and cells to RUNNING
                if all_column_ids:
                    Column.objects.filter(id__in=all_column_ids).update(
                        status=StatusType.RUNNING.value
                    )
                    cell_filter = Q(
                        column_id__in=all_column_ids,
                        dataset_id=snapshot_dataset_id,
                    )
                    if row_ids:
                        cell_filter &= Q(row_id__in=row_ids)
                    if failed_only:
                        cell_filter &= Q(status=CellStatus.ERROR.value)

                    from model_hub.services.agent_engine_groups import (
                        settle_before_reset,
                    )

                    settle_before_reset(Cell.objects.filter(cell_filter))
                    Cell.objects.filter(cell_filter).update(
                        status=CellStatus.RUNNING.value,
                        value="",
                        value_infos={},
                    )

                # Start workflow
                workflow_id = _start_cells_rerun(
                    experiment,
                    dataset_id=snapshot_dataset_id,
                    prompt_config_ids=epc_ids,
                    agent_config_ids=eac_ids,
                    row_ids=[] if row_ids_by_config is not None else list(set(row_ids)),
                    row_ids_by_config=row_ids_by_config,
                    failed_only=failed_only,
                    eval_template_ids=eval_template_ids,
                    max_concurrent_rows=data.get("max_concurrent_rows", 10),
                )

            logger.info(
                f"Started rerun-cells workflow {workflow_id} for experiment {experiment.id}"
            )

            return self._gm.success_response(
                {"message": "Cell rerun has started.", "workflow_id": workflow_id},
            )

        except target_admission.AgentTargetNotQualified as error:
            return target_admission.refusal_response(error)
        except Exception as e:
            logger.exception(f"Error in rerun-cells: {e}")
            return self._gm.internal_server_error_response(str(e))

    def _rerun_http_subset(self, request, experiment_id, data):
        from rest_framework.exceptions import ValidationError

        from model_hub.services.experiment_submit import (
            ExecutionKeyConflict,
            admit_submission,
        )
        from model_hub.services.http_experiment_source import (
            HTTP_SIDE_EFFECT_WARNING,
            select_http_retry,
            stage_http_mutation,
        )

        if transaction.get_connection().settings_dict.get("ATOMIC_REQUESTS"):
            return Response(
                {
                    "status": False,
                    "type": "about:blank",
                    "code": "service_unavailable",
                    "detail": "Experiment submission requires autocommit.",
                    "message": "Experiment submission requires autocommit.",
                },
                status=503,
            )
        organization = _request_organization(request)
        workspace = request_workspace(request)
        if workspace is None or not request.user.can_write_to_workspace(workspace):
            return Response(
                {
                    "status": False,
                    "type": "about:blank",
                    "code": "permission_denied",
                    "detail": "Workspace write permission is required.",
                    "message": "Workspace write permission is required.",
                },
                status=403,
            )
        try:
            with transaction.atomic():
                experiment = _lock_http_experiment(request, experiment_id, organization)
                target_admission._experiment_context(
                    str(experiment.pk), request=request
                )
                if select_http_retry(experiment, data) is None:
                    return None
                submission = stage_http_mutation(
                    experiment,
                    data,
                    workspace,
                    request.headers.get("Idempotency-Key"),
                    operation="retry",
                    actor=request.user,
                )
        except (Dataset.DoesNotExist, ExperimentsTable.DoesNotExist):
            return self._gm.not_found("Experiment not found")
        except target_admission.AgentTargetNotQualified as error:
            return target_admission.refusal_response(error)
        except ExecutionKeyConflict as error:
            return Response(
                {
                    "status": False,
                    "type": "about:blank",
                    "code": "execution_key_conflict",
                    "detail": str(error),
                    "message": str(error),
                },
                status=409,
            )
        except (ValueError, ValidationError) as error:
            return self._gm.bad_request(str(error))
        try:
            admitted = admit_submission(str(experiment_id), submission["admission_id"])
        except ExecutionKeyConflict as error:
            return Response(
                {
                    "status": False,
                    "type": "about:blank",
                    "code": "execution_key_conflict",
                    "detail": str(error),
                    "message": str(error),
                },
                status=409,
            )
        except target_admission.AgentTargetNotQualified as error:
            return target_admission.refusal_response(error)
        except (
            TemporalError,
            RuntimeError,
            OSError,
            TimeoutError,
            ValueError,
            DatabaseError,
        ):
            msg = (
                "HTTP admission is unconfirmed. Recover this request with the same Idempotency-Key. "
                + HTTP_SIDE_EFFECT_WARNING
            )
            return Response(
                {
                    "status": False,
                    "type": "about:blank",
                    "code": "experiment_admission_unconfirmed",
                    "detail": msg,
                    "message": msg,
                },
                status=503,
            )
        return self._gm.success_response(
            {
                "message": "HTTP retry admitted. " + HTTP_SIDE_EFFECT_WARNING,
                "workflow_id": admitted["workflow_id"],
            }
        )

    def _rerun_native_subset(
        self, request, organization, experiment, data, execution_key
    ):
        """Admit a native subset as one immutable plan; None keeps classic paths.

        Authorization, workspace write permission and the source dataset ->
        experiment -> snapshot lock order match whole-run admission. Rows and
        failed-only cells are resolved here, before any cell is reset.
        """
        from django.core.exceptions import ValidationError as DjangoValidationError

        from model_hub.models.native_experiment_runs import NativeExperimentSnapshot
        from model_hub.services.experiment_submit import (
            ACTIVE_SUBSET_REFUSAL,
            BOUND_EXECUTION_REFUSAL,
            ExecutionKeyConflict,
            admit_submission,
            stage_subset_submission,
        )

        if not NativeExperimentSnapshot.objects.filter(
            experiment_id=experiment.id
        ).exists():
            return None
        if transaction.get_connection().settings_dict.get("ATOMIC_REQUESTS"):
            return Response(
                {
                    "status": False,
                    "type": "about:blank",
                    "code": "service_unavailable",
                    "detail": "Experiment submission requires autocommit.",
                    "message": "Experiment submission requires autocommit.",
                },
                status=503,
            )
        workspace = request_workspace(request)
        if workspace is None or not request.user.can_write_to_workspace(workspace):
            return Response(
                {
                    "status": False,
                    "type": "about:blank",
                    "code": "permission_denied",
                    "detail": "Workspace write permission is required.",
                    "message": "Workspace write permission is required.",
                },
                status=403,
            )
        try:
            with transaction.atomic():
                scoped = _scoped_experiment_queryset(request, organization).filter(
                    id=experiment.id
                )
                dataset_ids = set(scoped.values_list("dataset_id", flat=True))
                datasets = list(
                    _scoped_dataset_queryset(request, organization)
                    .select_for_update(of=("self",))
                    .filter(pk__in=dataset_ids)
                    .order_by("id")
                )
                locked = list(scoped.select_for_update(of=("self",)).order_by("id"))
                if (
                    len(datasets) != 1
                    or len(locked) != 1
                    or locked[0].dataset_id != datasets[0].id
                ):
                    return self._gm.bad_request("Experiment not found.")
                state = stage_subset_submission(
                    locked[0], data, workspace, execution_key, actor=request.user
                )
        except ExecutionKeyConflict as error:
            if str(error) == ACTIVE_SUBSET_REFUSAL:
                waiting = _rerun_after_going_run(
                    request, experiment, data, execution_key
                )
                if waiting is not None:
                    return waiting
            still_running = _still_running_answer(data, error)
            if still_running is not None:
                return still_running
            return Response(
                {
                    "status": False,
                    "type": "about:blank",
                    "code": "execution_key_conflict",
                    "detail": str(error),
                    "message": str(error),
                },
                status=409,
            )
        except (ValueError, DjangoValidationError) as error:
            if str(error) == BOUND_EXECUTION_REFUSAL:
                waiting = _rerun_after_going_run(
                    request, experiment, data, execution_key
                )
                if waiting is not None:
                    return waiting
            still_running = _still_running_answer(data, error)
            if still_running is not None:
                return still_running
            return self._gm.bad_request(str(error))
        if state is None:
            return None
        try:
            state = admit_submission(str(experiment.id), state["admission_id"])
        except ExecutionKeyConflict as error:
            return Response(
                {
                    "status": False,
                    "type": "about:blank",
                    "code": "experiment_admission_cancelled",
                    "detail": str(error),
                    "message": str(error),
                },
                status=409,
            )
        except target_admission.AgentTargetNotQualified as error:
            return target_admission.refusal_response(error)
        except Exception as error:  # noqa: BLE001
            logger.warning(
                "Subset admission unconfirmed",
                experiment_id=str(experiment.id),
                error_type=type(error).__name__,
            )
            return Response(
                {
                    "status": False,
                    "type": "about:blank",
                    "code": "experiment_admission_unconfirmed",
                    "detail": (
                        "Rerun admission is unconfirmed. Retry the same request "
                        "with the same Idempotency-Key."
                    ),
                    "message": (
                        "Rerun admission is unconfirmed. Retry the same request "
                        "with the same Idempotency-Key."
                    ),
                },
                status=503,
            )
        return self._gm.success_response(
            {"message": "Cell rerun has started.", "workflow_id": state["workflow_id"]},
        )

    def _build_rescore_preview_payload(
        self, organization, experiment, data, selected_scoring
    ):
        """Validate targets and return (preview_dict, error_response) without writing."""
        from model_hub.models.experiments import ExperimentRun, ExperimentRunItem
        from model_hub.services.dataset_runs import run_label
        from model_hub.services.rescore_preview import (
            build_native_run_rescore_preview,
            build_rescore_dry_run_preview,
        )

        metric_ids = [str(mid) for mid in data.get("user_eval_metric_ids", [])]
        metrics = []
        if metric_ids:
            metrics = list(
                experiment.user_eval_template_ids.select_related("template").filter(
                    id__in=metric_ids
                )
            )
            found_ids = {str(m.id) for m in metrics}
            missing = set(metric_ids) - found_ids
            if missing:
                return None, self._gm.bad_request(
                    f"Eval metric IDs not found for this experiment: {missing}"
                )

        if selected_scoring:
            raw_cells = data.get("cells", [])
            run_ids = [str(sid) for sid in data.get("source_ids", [])]
            if not run_ids and raw_cells:
                run_ids = sorted(
                    {str(cell["run_id"]) for cell in raw_cells if cell.get("run_id")}
                )
            runs_qs = list(
                ExperimentRun.no_workspace_objects.filter(
                    id__in=run_ids,
                    experiment=experiment,
                    deleted=False,
                ).order_by("ordinal", "created_at")
            )
            if len(runs_qs) != len(set(run_ids)):
                return None, self._gm.bad_request(
                    "Selected runs not found in experiment."
                )
            items_qs = ExperimentRunItem.no_workspace_objects.filter(
                run_id__in=[r.id for r in runs_qs],
                deleted=False,
            )
            if raw_cells:
                example_ids = sorted(
                    {
                        str(cell["example_id"])
                        for cell in raw_cells
                        if cell.get("example_id")
                    }
                )
                if example_ids:
                    items_qs = items_qs.filter(example_id__in=example_ids)
            run_summaries = [
                {"run_id": str(r.id), "label": run_label(r.ordinal) or str(r.id)}
                for r in runs_qs
            ]
            preview = build_native_run_rescore_preview(
                run_items=list(
                    items_qs.order_by("run_id", "example_id", "trial_number")
                ),
                metrics=metrics,
                runs=run_summaries,
                experiment_id=experiment.id,
            )
            return preview, None

        snapshot_dataset_id = str(experiment.snapshot_dataset_id)
        failed_only = bool(data.get("failed_only", False))
        raw_cells = data.get("cells", [])
        col_to_metric: dict[str, str] = {}

        if metric_ids:
            edt_ids = [
                str(eid)
                for eid in ExperimentDatasetTable.objects.filter(
                    experiment=experiment,
                ).values_list("id", flat=True)
            ]
            per_edt_q = Q()
            for eid in edt_ids:
                for mid in metric_ids:
                    per_edt_q |= Q(
                        source_id__startswith=eid,
                        source_id__endswith=f"-sourceid-{mid}",
                    )
            eval_col_q = (
                per_edt_q
                & Q(
                    source__in=[
                        SourceChoices.EXPERIMENT_EVALUATION.value,
                        SourceChoices.EXPERIMENT_EVALUATION_TAGS.value,
                    ]
                )
            ) | Q(
                source_id__in=metric_ids,
                source__in=[
                    SourceChoices.EVALUATION.value,
                    SourceChoices.EVALUATION_TAGS.value,
                ],
            )
            eval_columns = list(
                Column.objects.filter(
                    eval_col_q,
                    dataset_id=snapshot_dataset_id,
                    deleted=False,
                )
            )
            for col in eval_columns:
                sid = str(col.source_id or "")
                _, marker, tail = sid.partition("-sourceid-")
                col_to_metric[str(col.id)] = tail if marker else sid
            col_ids = [col.id for col in eval_columns]
        else:
            col_ids = [cell["column_id"] for cell in raw_cells if cell.get("column_id")]

        if not col_ids:
            preview = build_rescore_dry_run_preview(
                cells=[],
                metrics=metrics,
                metric_id_by_column=col_to_metric,
                experiment_id=experiment.id,
            )
            return preview, None

        cell_filter = Q(
            column_id__in=col_ids,
            dataset_id=snapshot_dataset_id,
            deleted=False,
        )
        if raw_cells:
            row_ids = [cell["row_id"] for cell in raw_cells if cell.get("row_id")]
            if row_ids:
                cell_filter &= Q(row_id__in=row_ids)
        if failed_only:
            cell_filter &= Q(status=CellStatus.ERROR.value)

        preview_cells = list(
            Cell.objects.filter(cell_filter).order_by("row_id", "column_id")
        )
        preview = build_rescore_dry_run_preview(
            cells=preview_cells,
            metrics=metrics,
            metric_id_by_column=col_to_metric,
            experiment_id=experiment.id,
        )
        return preview, None


class ExperimentStopV2View(APIView):
    """Stop selected variants cooperatively without discarding completed cells."""

    from model_hub.serializers.experiment_contracts import (
        ExperimentStopResponseSerializer,
    )

    try:
        _rc_ser_mod = _importlib.import_module(
            "model_hub.serializers.experiment_run_control"
        )
        ExperimentRunControlResponseSerializer = (
            _rc_ser_mod.ExperimentRunControlResponseSerializer
        )
        ExperimentRunSelectionSerializer = _rc_ser_mod.ExperimentRunSelectionSerializer
    except ModuleNotFoundError:
        from model_hub.serializers.contracts import ModelHubEmptyRequestSerializer

        ExperimentRunControlResponseSerializer = None
        ExperimentRunSelectionSerializer = ModelHubEmptyRequestSerializer

    permission_classes = [IsAuthenticated]

    @validated_request(
        request_serializer=ExperimentRunSelectionSerializer,
        responses={
            200: ExperimentStopResponseSerializer,
            **(
                {202: ExperimentRunControlResponseSerializer}
                if ExperimentRunControlResponseSerializer is not None
                else {}
            ),
            **MODEL_HUB_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    def post(self, request, experiment_id):
        from model_hub.services.experiment_legacy_stop import legacy_stop_response

        try:
            ensure_run_control_enabled = _importlib.import_module(
                "model_hub.services.experiment_run_control_gate"
            ).ensure_run_control_enabled
            control_response = _importlib.import_module(
                "model_hub.views.experiment_run_control"
            ).control_response
        except ModuleNotFoundError:
            return legacy_stop_response(request, experiment_id)

        if "run_ids" not in request.validated_data:
            from django.http import Http404
            from rest_framework.exceptions import PermissionDenied

            from model_hub.services.experiment_run_control import selected_runs
            from model_hub.services.experiment_submit import cancel_pending_submission

            try:
                authorized_id, _ = selected_runs(request, experiment_id)
            except (Http404, PermissionDenied):
                legacy = legacy_stop_response(request, experiment_id)
                if legacy is not None:
                    return legacy
                raise
            workspace = request_workspace(request)
            if workspace is None or not request.user.can_write_to_workspace(workspace):
                return Response(
                    {
                        "status": False,
                        "type": "about:blank",
                        "code": "permission_denied",
                        "detail": "Workspace write permission is required.",
                        "message": "Workspace write permission is required.",
                    },
                    status=403,
                )
            cancelled = cancel_pending_submission(authorized_id)
            if cancelled is not None:
                return Response(
                    {
                        "status": True,
                        "result": {
                            "message": "Experiment stopped.",
                            "experiment_id": authorized_id,
                            "admission_state": "cancelled",
                            "admission_id": cancelled["admission_id"],
                            "workflows_cancelled": {"main": False, "reruns": 0},
                        },
                    }
                )
        legacy = legacy_stop_response(request, experiment_id)
        if legacy is not None:
            return legacy
        # F06: a stop that names run_ids is selected-run control (default OFF).
        ensure_run_control_enabled()
        return control_response(request, experiment_id, stopped=True)


_MONTH_ABBR = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()


class ExperimentNameSuggestionView(APIView):
    """Generate a suggested experiment name for a dataset.

    Format: DS_{dataset_name}_exp_{yy/mm/dd}[_vN]
    - Versioned: _v2, _v3, etc. when multiple experiments exist for the
      same dataset on the same day.
    - Max 98 characters. Dataset name is cropped if needed (min 4 chars).
    """

    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    MAX_LENGTH = 98
    MIN_NAME_LENGTH = 4

    def _build_suggestion(self, ds_name, date_str, suffix):
        """Build experiment name, cropping ds_name to fit within MAX_LENGTH."""
        fixed_length = len(f"DS__exp_{date_str}{suffix}")
        available = self.MAX_LENGTH - fixed_length
        if len(ds_name) > available:
            ds_name = ds_name[: max(available, self.MIN_NAME_LENGTH)]
        return f"DS_{ds_name}_exp_{date_str}{suffix}"

    @swagger_auto_schema(
        responses={
            200: ExperimentNameSuggestionResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        }
    )
    def get(self, request, dataset_id):
        try:
            organization = _request_organization(request)
            if organization is None:
                return self._gm.forbidden_response("Organization context is required.")
            dataset = Dataset.objects.filter(
                id=dataset_id,
                organization=organization,
                deleted=False,
            ).first()

            if not dataset:
                return self._gm.not_found("Dataset not found")

            today = datetime.now(UTC)
            date_str = today.strftime("%y/%m/%d")

            # Count today's experiments as starting version estimate
            today_count = ExperimentsTable.objects.filter(
                dataset=dataset,
                deleted=False,
                created_at__date=today.date(),
            ).count()

            # Collect all existing experiment names for collision check
            existing_names = set(
                ExperimentsTable.objects.filter(
                    dataset=dataset,
                    dataset__organization=organization,
                ).values_list("name", flat=True)
            )

            # Start from count-based version, increment on collision
            version = today_count + 1 if today_count >= 1 else 1
            suffix = f"_v{version}" if version >= 2 else ""
            suggested_name = self._build_suggestion(dataset.name, date_str, suffix)
            while suggested_name in existing_names and version <= 1000:
                version += 1
                suffix = f"_v{version}"
                suggested_name = self._build_suggestion(dataset.name, date_str, suffix)

            # Fallback: append short unique ID if still colliding
            if suggested_name in existing_names:
                uid = uuid.uuid4().hex[:6]
                suffix = f"_{uid}"
                suggested_name = self._build_suggestion(dataset.name, date_str, suffix)

            return self._gm.success_response({"suggested_name": suggested_name})

        except Exception as e:
            logger.exception(f"Error generating experiment name: {e}")
            return self._gm.internal_server_error_response(str(e))


class ExperimentNameValidationView(APIView):
    """Validate that an experiment name is unique within a dataset."""

    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    @swagger_auto_schema(
        responses={
            200: ExperimentNameValidationResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        }
    )
    def get(self, request):
        organization = _request_organization(request)
        if organization is None:
            return self._gm.forbidden_response("Organization context is required.")
        dataset_id = request.query_params.get("dataset_id")
        name = request.query_params.get("name", "").strip()

        if not dataset_id or not name:
            return self._gm.bad_request("dataset_id and name are required")

        dataset = Dataset.objects.filter(
            id=dataset_id, organization=organization, deleted=False
        ).first()
        if not dataset:
            return self._gm.not_found("Dataset not found")

        if experiment_name_exists(name, dataset):
            return self._gm.success_response(
                {"is_valid": False, "message": "Experiment name already exists"}
            )
        return self._gm.success_response({"is_valid": True})


def _request_graph_versions(request):
    """Graph versions whose graph is in the request's organization and workspace."""
    from agent_playground.models.graph_version import GraphVersion
    from tfc.utils.tenant_scope import scope_to_caller

    return scope_to_caller(
        GraphVersion.no_workspace_objects.select_related("graph"),
        request,
        organization_field="graph__organization",
        workspace_field="graph__workspace",
    )


def _request_prompt_versions(request):
    """Prompt versions whose template is in the request's organization and
    workspace."""
    from tfc.utils.tenant_scope import scope_to_caller

    return scope_to_caller(
        PromptVersion.objects.select_related("original_template"),
        request,
        organization_field="original_template__organization",
        workspace_field="original_template__workspace",
    )
