import ast
import base64
import copy
import io
import json
import os
import re
import time
import traceback
import uuid
from collections import defaultdict
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from functools import partial
from queue import Queue
from typing import Any

import json_repair
import pandas as pd
import requests
import structlog
from django.core.exceptions import ValidationError
from django.db import (
    DatabaseError,
    IntegrityError,
    InterfaceError,
    OperationalError,
    close_old_connections,
    connection,
    transaction,
)
from django.db.models import (
    Case,
    Count,
    DateTimeField,
    Exists,
    F,
    FloatField,
    IntegerField,
    Max,
    OuterRef,
    Prefetch,
    Q,
    Subquery,
    Sum,
    Value,
    When,
)
from django.db.models.functions import Cast, Coalesce
from django.forms import model_to_dict
from django.http import FileResponse, Http404
from django.shortcuts import get_object_or_404
from django.utils import timezone
from drf_yasg import openapi
from drf_yasg.utils import swagger_auto_schema
from rest_framework import serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.generics import CreateAPIView
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.authentication import workspace_read_only
from accounts.models.user import User
from agentic_eval.core.embeddings.embedding_manager import (
    EmbeddingManager,
)
from agentic_eval.core.utils.functions import is_uuid
from agentic_eval.core_evals.fi_evals import *  # noqa: F403
from agentic_eval.core_evals.fi_utils.token_count_helper import calculate_total_cost
from agentic_eval.core_evals.run_prompt.litellm_response import RunPrompt
from analytics.utils import (
    MixpanelEvents,
    get_mixpanel_properties,
    track_mixpanel_event,
)
from evaluations.constants import AGENT_EVALUATOR_TYPE_ID, FUTUREAGI_EVAL_TYPES

try:
    from evaluations.engine.instance import pin_source_for_metric
except ImportError:
    from model_hub._compat.ext_symbols import pin_source_for_metric
try:
    from evaluations.run_settings import run_settings
except ImportError:
    from model_hub._compat.eval_run_settings import run_settings
import numpy as np

from agentic_eval.core.embeddings.embedding_manager import (
    model_manager,
)
from model_hub.constants import (
    CREATE_KB_SDK_CODE,
    MAX_KB_SIZE,
    SDK_API_KEY_PLACEHOLDER,
    SDK_SECRET_KEY_PLACEHOLDER,
    UPDATE_KB_SDK_CODE,
    get_add_rows_code,
    get_curl_ts_code,
    get_python_add_columns_code,
)
from model_hub.db_routing import DATABASE_FOR_DATASET_LIST
from model_hub.models.api_key import ApiKey
from model_hub.models.choices import (
    BooleanChoices,
    CellStatus,
    DatasetSourceChoices,
    DatasetStatus,
    DataTypeChoices,
    DateTimeFormatChoices,
    EvalExplanationSummaryStatus,
    FeedbackSourceChoices,
    LiteLlmModelProvider,
    ModelChoices,
    ModelTypes,
    ProviderLogoUrls,
    SourceChoices,
    StatusType,
    determine_data_type,
)
from model_hub.models.dataset_imports import ImportImageSlotClaim
from model_hub.models.develop_annotations import Annotations, AnnotationsLabels
from model_hub.models.develop_dataset import (
    Cell,
    Column,
    Dataset,
    Files,
    KnowledgeBaseFile,
    Row,
)
from model_hub.models.develop_optimisation import (
    OptimizationDataset,
)
from model_hub.models.eval_groups import EvalGroup
from model_hub.models.evals_metric import (
    EvalTemplate,
    EvalTemplateVersion,
    Feedback,
    UserEvalMetric,
)
from model_hub.models.experiments import ExperimentDatasetTable, ExperimentsTable
from model_hub.models.optimize_dataset import OptimizeDataset
from model_hub.models.run_prompt import PromptVersion, RunPrompter
from model_hub.selectors.feedback import resolve_feedback_template_data
from model_hub.serializers.catalog_queries import DatasetEvaluationsQuerySerializer
from model_hub.serializers.contracts import (
    APPROVED_HUGGINGFACE_EMBEDDING_MODELS,
    MODEL_HUB_ERROR_RESPONSES,
    AddAsNewDatasetRequestSerializer,
    AddRowsFromFileRequestSerializer,
    BaseColumnsResponseSerializer,
    CloneDatasetRequestSerializer,
    ColumnConfigResponseSerializer,
    CompareDatasetStatsRequestSerializer,
    CompareEvalsListRequestSerializer,
    CompareExperimentEvalRequestSerializer,
    ComparePreviewRunEvalRequestSerializer,
    CompareStartEvalsRequestSerializer,
    DatasetAddColumnsRequestSerializer,
    DatasetAddEmptyColumnsRequestSerializer,
    DatasetAddEmptyRowsRequestSerializer,
    DatasetAddRowsRequestSerializer,
    DatasetCellDataRequestSerializer,
    DatasetColumnDetailResponseSerializer,
    DatasetExplanationSummaryResponseSerializer,
    DatasetJsonSchemaResponseSerializer,
    DatasetMultipleStaticColumnsRequestSerializer,
    DatasetRowDataRequestSerializer,
    DatasetSdkRowsRequestSerializer,
    DatasetStaticColumnRequestSerializer,
    DatasetTableQuerySerializer,
    DatasetUpdateCellValueRequestSerializer,
    DatasetUpdateColumnNameRequestSerializer,
    DatasetUpdateColumnTypeRequestSerializer,
    DuplicateDatasetRequestSerializer,
    DuplicateRowsRequestSerializer,
    EmbeddingsResponseSerializer,
    EvalConfigQuerySerializer,
    EvalStructureQuerySerializer,
    ExperimentDatasetTableQuerySerializer,
    FeedbackDetailsResponseSerializer,
    HuggingFaceDatasetDetailRequestSerializer,
    HuggingFaceDatasetDetailResponseSerializer,
    HuggingFaceDatasetListRequestSerializer,
    HuggingFaceDatasetListResponseSerializer,
    KnowledgeBaseReadinessResponseSerializer,
    KnowledgeBaseRetryRequestSerializer,
    KnowledgeBaseRetryResponseSerializer,
    LegacyKnowledgeBaseBulkDeleteRequestSerializer,
    LegacyKnowledgeBaseCreateResponseSerializer,
    LegacyKnowledgeBaseFileDeleteRequestSerializer,
    LegacyKnowledgeBaseFilesRequestSerializer,
    LegacyKnowledgeBaseFilesResponseSerializer,
    LegacyKnowledgeBaseListResponseSerializer,
    LegacyKnowledgeBaseMutationRequestSerializer,
    LegacyKnowledgeBaseMutationResponseSerializer,
    LegacyKnowledgeBaseSdkCodeResponseSerializer,
    LegacyKnowledgeBaseTableQuerySerializer,
    LegacyKnowledgeBaseTableResponseSerializer,
    ManualDatasetCreateRequestSerializer,
    MergeDatasetRequestSerializer,
    ModelHubEmptyRequestSerializer,
    ModelHubErrorResponseSerializer,
    ModelHubEvalConfigResponseSerializer,
    ModelHubStringResultResponseSerializer,
    PreviewRunEvalRequestSerializer,
    SingleRowEvaluationRequestSerializer,
    SingleRowEvaluationResponseSerializer,
    StartEvalsProcessRequestSerializer,
    StopUserEvalRequestSerializer,
    UserEvalMutationRequestSerializer,
    UserEvalUpdateRequestSerializer,
)
from model_hub.serializers.develop_dataset import (
    ColumnSerializer,
    CompareDatasetSerializer,
    DatasetSerializer,
    FeedbackSerializer,
    FeedbackTemplateResponseSerializer,
    FileSerializer,
    KnowledgeBaseFileSerializer,
)
from model_hub.serializers.develop_dataset_contracts import (
    AddUserEvalResponseSerializer,
    ColumnTypeConversionResponseSerializer,
    CompareDatasetDeleteResponseSerializer,
    CompareDatasetResponseSerializer,
    CompareDatasetRowResponseSerializer,
    CompareDatasetStatsResponseSerializer,
    CompareEvalListResponseSerializer,
    DatasetAddRowsResponseSerializer,
    DatasetCellDataResponseSerializer,
    DatasetColumnRunsStatusQuerySerializer,
    DatasetColumnRunsStatusResponseSerializer,
    DatasetColumnsMutationResponseSerializer,
    DatasetCopyResponseSerializer,
    DatasetDetailsResponseSerializer,
    DatasetListQuerySerializer,
    DatasetListResponseSerializer,
    DatasetNamesResponseSerializer,
    DatasetRowDataResponseSerializer,
    DatasetSdkRowsResponseSerializer,
    DatasetSettingsRequestSerializer,
    DatasetTableResponseSerializer,
    DeleteUserEvalRequestSerializer,
    DevelopDatasetMessageResponseSerializer,
    DuplicateDatasetResponseSerializer,
    DuplicateRowsResponseSerializer,
    EvalFunctionListResponseSerializer,
    EvalListResponseSerializer,
    EvalPreviewResponseSerializer,
    EvalStructureResponseSerializer,
    ManualDatasetCreateResponseSerializer,
    MergeDatasetResponseSerializer,
    ProviderStatusResponseSerializer,
    UserEvalStatusResponseSerializer,
)
from model_hub.serializers.develop_optimisation import EvalTemplateSerializer
from model_hub.serializers.eval_runner import UserEvalSerializer
from model_hub.serializers.experiments import DerivedDatasetSerializer
from model_hub.services import import_image_slots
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
from model_hub.services.dataset_agents import scoped_dataset_config
from model_hub.services.dataset_cell_media import (
    UPLOAD_BUCKET_NAME,
    discard_stored,
    store_audio,
    store_document,
    store_image,
)
from model_hub.services.dataset_failed_filters import (
    COLLAB_FILTERS,
    FAILED_FILTERS,
    apply_collab_filter,
    apply_failed_filter,
    apply_nested_filter,
    failure_counts,
    nested_filter_path,
    validate_read_columns,
    validate_row_ids_filter,
)
from model_hub.services.dataset_quick_tests import without_quick_tests
from model_hub.services.dataset_read_columns import readable_columns
from model_hub.services.dataset_row_state import attach_row_state
from model_hub.services.dataset_schema import (
    added_rows_refusal,
    imported_rows_refusal,
    is_empty_cell_value,
    normalize_added_cell_value,
)
from model_hub.services.dataset_splits import project_split_membership
from model_hub.services.dataset_table_format import (
    format_table_column,
    format_table_row,
)
from model_hub.services.dataset_table_snapshot import (
    DATASET_TABLE_EXACT_MAX_COLUMNS,
    DatasetTableCursorError,
    DatasetTableExactLimitExceeded,
    DatasetTableReadDeadline,
    DatasetTableReadDeadlineExceeded,
    DatasetTableSnapshotChanged,
    DatasetTableSnapshotUnavailable,
    assert_dataset_table_cells_within_limits,
    assert_dataset_table_response_within_limits,
    assert_dataset_table_revision,
    assert_dataset_table_shape_within_limits,
    begin_repeatable_read_snapshot,
    capture_dataset_table_revision,
    decode_dataset_table_cursor,
    encode_dataset_table_cursor,
)
from model_hub.services.dataset_transforms import (
    transform_added_rows,
    transform_imported_frame,
)
from model_hub.services.derived_variable_service import (
    cleanup_derived_variables_for_column,
    rename_derived_variables_in_run_prompter,
)
from model_hub.services.expression_language import ExpressionError
from model_hub.services.expression_rows import filter_expression_rows
from model_hub.services.gateway_provider_keys import get_gateway_provider_names
from model_hub.services.huggingface_access import hub_headers, organization_hub_token
from model_hub.services.huggingface_catalog import catalog_page
from model_hub.services.row_activity_writes import row_activity_requests
from model_hub.tasks.develop_dataset import ingest_files_to_s3, remove_kb_files
from model_hub.types import ConversionResult
from model_hub.utils.annotation_queue_helpers import (
    TEXT_FILTER_LOOKUPS,
    or_text_filter_q,
)
from model_hub.utils.api_column_request import (
    VECTOR_DB_UNAVAILABLE_MESSAGE,
    VECTOR_DB_URL_SUB_TYPES,
    ApiColumnError,
    check_client_address,
    check_weaviate_address,
    conditional_api_config_error,
    dataset_for_cell,
    redirect_message,
    resolve_secret_value,
    response_text,
    sanitize_operation_metadata,
    scoped_secrets,
    send_api_request,
    vector_db_config_error,
)
from model_hub.utils.column_concurrency import bounded_concurrency
from model_hub.utils.compare_cleanup import (
    start_compare_cleanup,
    start_local_sweeper,
)
from model_hub.utils.eval_reasons import (
    MIN_ROWS_FOR_CRITICAL_ISSUES,
    get_explanation_summary,
)
from model_hub.utils.eval_result_columns import infer_eval_result_column_data_type
from model_hub.utils.evals import (
    FUNCTION_CONFIG_EVALS,
    NOT_UI_EVALS,
    USE_CASE_MAPPING,
)
from model_hub.utils.file_reader import FileProcessor
from model_hub.utils.function_eval_params import (
    has_function_params_schema,
    normalize_eval_runtime_config,
    params_with_defaults_for_response,
)
from model_hub.utils.kb_helpers import (
    cancel_kb_ingestion_workflow,
    schedule_kb_ingestion_on_commit,
)
from model_hub.utils.optimizer_prompt_text import (
    OptimizerCopyRefused,
    optimizer_column_references,
    remap_optimizer_messages,
)
from model_hub.utils.SQL_queries import SQLQueryHandler
from model_hub.utils.synthetic_task_manager import SyntheticTaskManager
from model_hub.utils.utils import contains_sql, get_diff
from model_hub.utils.workspace_scope import (
    knowledge_base_in_scope,
)
from model_hub.views.eval_runner import EvaluationRunner
from model_hub.views.run_prompt import PROVIDERS_WITH_JSON
from model_hub.views.utils.dataset_limit import (
    dataset_add_refusal,
    dataset_row_limit_reached_response,
)
from model_hub.views.utils.dataset_readiness import (
    dataset_import_grid_response,
    dataset_import_refusal,
)
from model_hub.views.utils.evals import process_eval_for_single_row
from model_hub.views.utils.utils import (
    get_recommendations,
    validate_file_url,
)
from sdk.utils.helpers import _get_api_call_type, _without_unconfigured_jev_label
from tfc.constants.api_calls import (
    DATASET_EVALUATION_SOURCE,
    APICallStatusChoices,
    APICallTypeChoices,
)

# Define a Temporal activity for running the evaluation
from tfc.ee_gates import strip_turing_from_config_options
from tfc.middleware.workspace_context import get_current_workspace
from tfc.routers import primary_required, uses_db
from tfc.telemetry import wrap_for_thread
from tfc.temporal import temporal_activity
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_errors import build_error_envelope
from tfc.utils.api_serializers import DatasetLimitCheckFailedErrorSerializer
from tfc.utils.base_viewset import limit_to_readable_workspace
from tfc.utils.error_codes import get_error_message
from tfc.utils.functions import (
    calculate_column_average,
    get_eval_stats,
    get_prompt_stats,
)
from tfc.utils.general_methods import GeneralMethods
from tfc.utils.parse_errors import parse_serialized_errors

try:
    from tfc.utils.ssrf_guard import https_refusal_message
except ImportError:
    from model_hub._compat.ssrf_guard import https_refusal_message
from tfc.utils.storage import (
    download_json_from_s3,
    get_compare_local_dir,
    get_compare_metadata_path,
    is_own_storage_url,
    upload_audio_to_s3,
    upload_audio_to_s3_duration,
    upload_compare_json_to_s3,
    upload_document_to_s3,
    upload_file_to_s3,
    upload_image_to_s3,
)

try:
    from tfc.utils.tenant_scope import scope_to_caller
except ImportError:
    from model_hub._compat.tenant_scope import scope_to_caller
from tracer.utils.sdk_urls import sdk_base_url_export

try:
    from ee.usage.utils.usage_entries import (
        ROW_LIMIT_REACHED_MESSAGE,
        log_and_deduct_cost_for_resource_request,
    )
except ImportError:
    ROW_LIMIT_REACHED_MESSAGE = None
    log_and_deduct_cost_for_resource_request = None

from model_hub.utils.comparison_scope import (
    require_comparison_datasets,
    require_comparison_metadata,
    require_comparison_rows,
)

logger = structlog.get_logger(__name__)


def _with_legacy_sdk_aliases(item):
    """Add the camelCase keys read by already released SDKs."""
    aliased = {**item, "datasetId": item["dataset_id"]}
    if "model_type" in item:
        aliased["modelType"] = item["model_type"]
    return aliased


class _MediaUploadError(Exception):
    """Per-cell media upload failure reported to the caller instead of writing an empty cell."""


def _media_upload_failure_message(media_type: str, exc: Exception) -> str:
    return https_refusal_message(exc) or f"Failed to upload {media_type}."


def _record_media_upload(uploaded, url, object_key):
    if uploaded is not None and isinstance(url, str) and url.endswith(f"/{object_key}"):
        uploaded.append((UPLOAD_BUCKET_NAME, object_key))


def _request_organization(request):
    return getattr(request, "organization", None)


def _request_workspace_filter(
    request, field_name="workspace", *, organization_lookup="organization"
):
    organization = _request_organization(request)
    if organization is None or not hasattr(request, "workspace"):
        return Q(pk__in=[])

    workspace = getattr(request, "workspace", None)
    if not workspace:
        from tfc.utils.base_viewset import no_workspace_q

        # Every workspace for an organization Admin or Owner, else none.
        return no_workspace_q(
            request,
            organization=organization,
            organization_lookup=organization_lookup,
        )

    if workspace.organization_id != organization.pk:
        return Q(pk__in=[])

    if getattr(workspace, "is_default", False):
        return (
            Q(**{field_name: workspace})
            | Q(
                **{
                    f"{field_name}__is_default": True,
                    f"{field_name}__organization_id": workspace.organization_id,
                }
            )
            | Q(**{f"{field_name}__isnull": True})
        )

    return Q(**{field_name: workspace})


def _cached_comparison_matches_selection(
    metadata, dataset_id, dataset_ids, base_column_name
):
    requested_ids = [str(dataset_id), *(str(ds_id) for ds_id in dataset_ids)]
    stored_ids = metadata.get("comparison_datasets")
    return (
        isinstance(stored_ids, list)
        and str(metadata.get("base_dataset_id")) == str(dataset_id)
        and [str(ds_id) for ds_id in stored_ids] == requested_ids
        and metadata.get("base_column_name") == base_column_name
    )


def _request_dataset_queryset(request):
    from model_hub.services.dataset_permissions import visible_datasets

    organization = _request_organization(request)
    if organization is None:
        return Dataset.objects.none()
    return visible_datasets(
        request,
        Dataset.objects.filter(
            _request_workspace_filter(request),
            organization=organization,
            deleted=False,
        ),
    )


def _request_dataset_or_legacy_owner(request, dataset_id):
    from tfc.utils.base_viewset import withholds_workspace_rows

    dataset = _request_dataset_queryset(request).filter(id=dataset_id).first()
    if dataset is not None:
        return dataset
    workspace = getattr(request, "workspace", None) or get_current_workspace()
    if (
        workspace is None
        and not withholds_workspace_rows(request)
        and getattr(request, "user", None) is not None
        and request.user.is_authenticated
    ):
        return Dataset.no_workspace_objects.filter(
            id=dataset_id,
            organization=_request_organization(request),
            workspace__isnull=True,
            user=request.user,
            deleted=False,
        ).first()
    return None


def _comparison_out_of_scope(request):
    """Whether a comparison request can name no dataset: it has no
    organization, or no workspace and a user without access to every
    workspace of the organization."""
    organization = getattr(request, "organization", None)
    return organization is None or (
        getattr(request, "workspace", None) is None
        and not request.user.has_global_workspace_access(organization)
    )


def _comparison_dataset_queryset(request):
    """The datasets a comparison request may name: the request's datasets.

    A user with access to every workspace of the organization keeps the
    organization's datasets when no workspace is bound, as in each of its
    workspaces, where the dataset access controls hide none from them.
    """
    datasets = _request_dataset_queryset(request)
    organization = getattr(request, "organization", None)
    if (
        organization is not None
        and getattr(request, "workspace", None) is None
        and request.user.has_global_workspace_access(organization)
    ):
        datasets = datasets | Dataset.objects.filter(
            _request_workspace_filter(request),
            organization=organization,
            deleted=False,
        )
    return datasets


def _request_column_queryset(request):
    organization = _request_organization(request)
    if organization is None:
        return Column.no_workspace_objects.none()
    return Column.no_workspace_objects.filter(
        _request_workspace_filter(
            request,
            field_name="dataset__workspace",
            organization_lookup="dataset__organization",
        ),
        dataset__in=_request_dataset_queryset(request),
        dataset__organization=organization,
        dataset__deleted=False,
        deleted=False,
    )


def _request_row_queryset(request, dataset=None):
    organization = _request_organization(request)
    if organization is None:
        return Row.no_workspace_objects.none()
    queryset = Row.no_workspace_objects.filter(
        _request_workspace_filter(
            request,
            field_name="dataset__workspace",
            organization_lookup="dataset__organization",
        ),
        dataset__in=_request_dataset_queryset(request),
        dataset__organization=organization,
        dataset__deleted=False,
        deleted=False,
    )
    if dataset is not None:
        queryset = queryset.filter(dataset=dataset)
    return queryset


def _request_feedback_queryset(request):
    organization = _request_organization(request)
    if organization is None:
        return Feedback.no_workspace_objects.none()
    return Feedback.no_workspace_objects.filter(
        _request_workspace_filter(request),
        organization=organization,
        deleted=False,
    )


def _request_user_eval_metric_queryset(request, dataset_id=None):
    organization = _request_organization(request)
    if organization is None:
        return UserEvalMetric.objects.none()
    queryset = UserEvalMetric.objects.filter(
        _request_workspace_filter(
            request,
            field_name="dataset__workspace",
            organization_lookup="organization",
        ),
        dataset__in=_request_dataset_queryset(request),
        organization=organization,
        dataset__deleted=False,
        deleted=False,
    )
    if dataset_id is not None:
        queryset = queryset.filter(dataset_id=dataset_id)
    return queryset


def _experiment_eval_scope(request, dataset, experiment_id):
    """An experiment's evaluations, as ``(experiment, metrics)``.

    The experiment is the caller's (organization and workspace through its
    dataset) and belongs to ``dataset``, the dataset in the URL: its own
    dataset or its snapshot. ``metrics`` are that experiment's evaluations
    (``source_id``) on either of its datasets, because a v2 experiment writes
    them on its snapshot while the experiment page addresses its own dataset.
    ``(None, None)`` when no such experiment is reachable, or when
    ``experiment_id`` is not an id at all.
    """
    try:
        experiment_id = uuid.UUID(str(experiment_id))
    except (ValueError, TypeError, AttributeError):
        return None, None
    experiment = (
        scope_to_caller(
            ExperimentsTable.objects.all(),
            request,
            organization_field="dataset__organization",
            workspace_field="dataset__workspace",
        )
        .filter(
            Q(dataset_id=dataset.id) | Q(snapshot_dataset_id=dataset.id),
            id=experiment_id,
        )
        .first()
    )
    if experiment is None:
        return None, None
    dataset_ids = {
        pk for pk in (experiment.dataset_id, experiment.snapshot_dataset_id) if pk
    }
    metrics = _request_user_eval_metric_queryset(request).filter(
        dataset_id__in=dataset_ids, source_id=str(experiment.id)
    )
    return experiment, metrics


# Saving an evaluation with a re-score (edit_and_run_user_eval with run). An
# experiment's evaluation is scored by its experiment, never by the dataset
# evaluation runner: that runner has no column of its own for it.
EDIT_QUEUED = "Column evaluation updated and queued for processing"
HTTP_SOURCE_SAVED_NOT_SCORED = (
    "Saved. This experiment calls an HTTP endpoint, so a row is scored with "
    "this change only when it is sent again. Retry failed rows from the Data "
    "tab or a failed cell; to score every row, create a new experiment. The "
    "scores shown are from before your change."
)
EXPERIMENT_RUN_GOING_REFUSAL = (
    "This experiment is still running. Stop it, or wait for it to finish, "
    "then run evaluations again."
)
EXPERIMENT_EVAL_NOT_LISTED_REFUSAL = (
    "This evaluation isn't one of this experiment's evaluations, so it can't "
    "be re-scored here. Nothing was saved."
)
SAVED_NOT_SCORED_BECAUSE = (
    "Your change to this evaluation is saved, but it wasn't scored: {reason}"
)
SAVED_NOT_SCORED = (
    "Your change to this evaluation is saved, but it wasn't scored. "
    "Run the evaluation again."
)


def _evaluation_scores_http_source(eval_metric, experiment=None):
    """Whether ``eval_metric`` scores the output of an HTTP endpoint source.

    Such output is scored only inside the endpoint's own run. The dataset
    evaluation runner has no column to score it in, and the experiment's
    evaluation-only rerun refuses it, so neither can re-score it on its own.
    ``experiment`` is the experiment the request named, when it named one;
    any other experiment that lists this evaluation counts too.
    """
    from model_hub.services.http_experiment_source import http_source_ids

    if experiment is not None and http_source_ids(experiment):
        return True
    return ExperimentDatasetTable.no_workspace_objects.filter(
        experiment__user_eval_template_ids=eval_metric,
        experiment__deleted=False,
        deleted=False,
        legacy_prompt_config__target_type="http",
    ).exists()


def _evaluation_experiment(request, dataset, eval_metric, experiment=None):
    """The caller's experiment whose evaluation ``eval_metric`` is, or None.

    ``experiment`` is the one the request named (already in scope). Without
    one, an evaluation reached through a dataset address is still an
    experiment's when an experiment on that dataset (its own or its snapshot)
    lists it.
    """
    if experiment is not None:
        return experiment
    candidate_ids = ExperimentsTable.no_workspace_objects.filter(
        user_eval_template_ids=eval_metric
    ).values_list("id", flat=True)
    for candidate_id in candidate_ids:
        owner, _ = _experiment_eval_scope(request, dataset, candidate_id)
        if owner is not None:
            return owner
    return None


def _experiment_rescore_plan(request, experiment, eval_metric, gm):
    """How a re-score of an experiment's evaluation runs, decided before saving.

    Returns ``(plan, refusal)``. A refusal is the response to send; nothing
    has been written when it is sent.

    * ``"http"``: the experiment calls an HTTP endpoint, whose output is
      scored only when a row is sent again. The edit is saved, not scored.
    * ``"sweeper"``: an experiment from before run snapshots. The evaluation
      sweeper scores it, as it does for Run evaluations.
    * ``"rerun"``: handed to the experiment's evaluation-only rerun after the
      save, the door Run evaluations uses. What that rerun would refuse and
      can be known now is checked here first.

    A run that is going refuses every plan of an experiment with a snapshot,
    the HTTP one first: a run scores its later rows with the live
    evaluation, so a change saved now would reach them.
    """
    from model_hub.services.experiment_submit import run_is_going

    if experiment.snapshot_dataset_id and run_is_going(experiment):
        return None, gm.bad_request(EXPERIMENT_RUN_GOING_REFUSAL)
    from model_hub.models.native_experiment_runs import NativeExperimentSnapshot

    if (
        _evaluation_scores_http_source(eval_metric, experiment)
        and not NativeExperimentSnapshot.objects.filter(experiment=experiment).exists()
    ):
        return "http", None
    if not experiment.snapshot_dataset_id:
        return "sweeper", None

    from model_hub.services.experiment_submit import validate_execution_key
    from model_hub.utils.workspace_scope import request_workspace
    from model_hub.views.experiments import _scoped_experiment_queryset

    organization = getattr(request, "organization", None) or request.user.organization
    if (
        not _scoped_experiment_queryset(request, organization)
        .filter(id=experiment.id)
        .exists()
    ):
        return None, gm.not_found("Eval not found")
    if not experiment.user_eval_template_ids.filter(id=eval_metric.id).exists():
        return None, gm.bad_request(EXPERIMENT_EVAL_NOT_LISTED_REFUSAL)
    try:
        validate_execution_key(request.headers.get("Idempotency-Key"))
    except ValueError as error:
        return None, gm.bad_request(str(error))
    if NativeExperimentSnapshot.objects.filter(experiment_id=experiment.id).exists():
        if transaction.get_connection().settings_dict.get("ATOMIC_REQUESTS"):
            return None, gm.internal_server_error_response(
                "Experiment submission requires autocommit."
            )
        workspace = request_workspace(request)
        if workspace is None or not request.user.can_write_to_workspace(workspace):
            return None, gm.forbidden_response(
                "Workspace write permission is required."
            )
    return "rerun", None


def _hand_over_reason(response):
    """The rerun's own fixed sentence for why it did not start, else None.

    Only these are repeated to a person; any other answer (an exception's
    text, a code) is not.
    """
    from model_hub.views.experiments import (
        EVAL_RERUN_NOT_STARTED,
        NO_EVAL_COLUMNS_FOUND,
    )

    fixed = {EVAL_RERUN_NOT_STARTED, NO_EVAL_COLUMNS_FOUND}
    data = getattr(response, "data", None)
    if isinstance(data, dict):
        for key in ("detail", "message", "result"):
            value = data.get(key)
            if isinstance(value, str) and value.strip() in fixed:
                return value.strip()
    return None


def _request_experiment_dataset_queryset(request):
    organization = _request_organization(request)
    if organization is None:
        return ExperimentDatasetTable.objects.none()
    fk_scope = Q(experiment__dataset__organization=organization) & (
        _request_workspace_filter(
            request,
            field_name="experiment__dataset__workspace",
            organization_lookup="experiment__dataset__organization",
        )
    )
    legacy_scope = Q(
        experiments_datasets_created__dataset__organization=organization
    ) & (
        _request_workspace_filter(
            request,
            field_name="experiments_datasets_created__dataset__workspace",
            organization_lookup="experiments_datasets_created__dataset__organization",
        )
    )
    return ExperimentDatasetTable.objects.filter(
        fk_scope | legacy_scope,
        deleted=False,
    ).distinct()


class ExperimentDatasetIntegrityError(RuntimeError):
    """An EDT has ambiguous or tenant-inconsistent ownership/projection state."""


def _bounded_dataset_error(*, status_code, code, detail):
    return Response(
        {
            "status": False,
            "code": code,
            "detail": detail,
        },
        status=status_code,
    )


def _request_experiment_queryset(request, *, listed_only=False):
    """``listed_only`` drops the hidden hosts of quick tests (list reads); its
    only caller today resolves one experiment by id, which must still find them."""
    organization = _request_organization(request)
    if organization is None:
        return ExperimentsTable.objects.none()
    queryset = ExperimentsTable.objects.filter(
        _request_workspace_filter(
            request,
            field_name="dataset__workspace",
            organization_lookup="dataset__organization",
        ),
        dataset__organization=organization,
        dataset__deleted=False,
        deleted=False,
    )
    if listed_only:
        from model_hub.services.dataset_quick_tests import without_quick_tests

        queryset = without_quick_tests(queryset)
    return queryset


def _scoped_experiment_for_dataset(request, experiment_dataset, *, deadline=None):
    """Resolve the FK/legacy parent only when both relationships agree.

    The migration window permits both links to exist.  Picking the FK before
    checking its tenant used to let a legacy in-scope relation select a foreign
    FK parent.  Treat disagreement as corrupt state and disclose no parent.
    """

    parent_ids = set()
    if experiment_dataset.experiment_id:
        parent_ids.add(experiment_dataset.experiment_id)
    if deadline is not None:
        deadline.before_query()
    parent_ids.update(
        ExperimentsTable.no_workspace_objects.filter(
            experiments_datasets=experiment_dataset,
            deleted=False,
        ).values_list("id", flat=True)
    )
    if len(parent_ids) != 1:
        raise ExperimentDatasetIntegrityError(
            "The experiment dataset has ambiguous experiment ownership."
        )

    if deadline is not None:
        deadline.before_query()
    experiment = (
        _request_experiment_queryset(request)
        .select_related("dataset", "snapshot_dataset", "column")
        .filter(id=next(iter(parent_ids)))
        .first()
    )
    if experiment is None:
        raise ExperimentDatasetIntegrityError(
            "The experiment dataset is outside the active request scope."
        )
    return experiment


def _experiment_for_dataset(experiment_dataset):
    return (
        experiment_dataset.experiment
        or experiment_dataset.experiments_datasets_created.filter(deleted=False).first()
    )


def _request_eval_template_queryset(request, include_system=True):
    organization = _request_organization(request)
    if organization is None:
        organization_filter = Q(pk__in=[])
    else:
        organization_filter = Q(organization=organization) & (
            _request_workspace_filter(request)
        )
    if not include_system:
        return EvalTemplate.no_workspace_objects.filter(
            organization_filter,
            deleted=False,
        )

    return EvalTemplate.no_workspace_objects.filter(
        Q(
            owner=OwnerChoices.SYSTEM.value,
            organization__isnull=True,
            workspace__isnull=True,
        )
        | organization_filter,
        deleted=False,
    )


def _uuid_or_none(value: object) -> uuid.UUID | None:
    try:
        return uuid.UUID(str(value))
    except ValueError:
        return None


def _request_lacks_compare_scope(request: Any) -> bool:
    """True when the request has no organization, or has no workspace and the
    user cannot read every workspace of the organization."""
    organization = getattr(request, "organization", None)
    if organization is None:
        return True
    if getattr(request, "workspace", None) is not None:
        return False
    return not request.user.has_global_workspace_access(organization)


def _scoped_eval_template(request: Any, template_id: object) -> EvalTemplate | None:
    """The template when the request organization owns it, or when it is a
    system template with no organization."""
    organization = _request_organization(request)
    template_uuid = _uuid_or_none(template_id)
    if organization is None or template_uuid is None:
        return None
    return EvalTemplate.no_workspace_objects.filter(
        Q(organization=organization)
        | Q(owner=OwnerChoices.SYSTEM.value, organization__isnull=True),
        id=template_uuid,
        deleted=False,
    ).first()


def _datasets_in_request_scope(request: Any, dataset_ids: list[Any]) -> bool:
    """True when every id names a dataset in the request scope."""
    requested = {_uuid_or_none(dataset_id) for dataset_id in dataset_ids}
    if None in requested:
        return False
    found: int = _request_dataset_queryset(request).filter(id__in=requested).count()
    return found == len(requested)


def _scoped_compare_selection(
    request: Any, dataset_ids: list[str], dataset_info: dict[Any, Any]
) -> dict[str, Dataset] | None:
    """Resolve the datasets and rows a comparison request names.

    Every id in ``dataset_ids``, every dataset key in ``dataset_info`` and
    every row id in it must resolve in the request scope, and each row must
    belong to the dataset it is listed under. Returns the datasets of the
    request by id, or None.
    """
    requested_datasets: set[uuid.UUID] = set()
    requested_rows: dict[uuid.UUID, uuid.UUID] = {}
    for dataset_id in dataset_ids:
        dataset_uuid = _uuid_or_none(dataset_id)
        if dataset_uuid is None:
            return None
        requested_datasets.add(dataset_uuid)
    for rows_by_dataset in dataset_info.values():
        if not isinstance(rows_by_dataset, dict):
            return None
        for dataset_key, row_id in rows_by_dataset.items():
            dataset_uuid = _uuid_or_none(dataset_key)
            row_uuid = _uuid_or_none(row_id)
            if dataset_uuid is None or row_uuid is None:
                return None
            if requested_rows.setdefault(row_uuid, dataset_uuid) != dataset_uuid:
                return None
            requested_datasets.add(dataset_uuid)

    datasets = {
        dataset.id: dataset
        for dataset in _request_dataset_queryset(request).filter(
            id__in=requested_datasets
        )
    }
    if len(datasets) != len(requested_datasets):
        return None
    # Rows deleted after the comparison was built are still in scope; the
    # caller skips them as before.
    found_rows = dict(
        Row.all_objects.filter(
            _request_workspace_filter(request, field_name="dataset__workspace"),
            dataset__organization=_request_organization(request),
            id__in=requested_rows,
        ).values_list("id", "dataset_id")
    )
    if found_rows != requested_rows:
        return None
    return {str(dataset_id): dataset for dataset_id, dataset in datasets.items()}


def _read_compare_metadata(compare_id: str | uuid.UUID) -> dict[str, Any] | None:
    """The stored metadata of a comparison on this server, or None."""
    metadata_path = get_compare_metadata_path(compare_id)
    for _attempt in range(5):
        try:
            with open(metadata_path) as f:
                metadata = json.load(f)
        except ValueError:
            # The builder rewrites the file while it runs; read it again.
            time.sleep(0.1)
            continue
        except OSError:
            return None
        return metadata if isinstance(metadata, dict) else None
    return None


def _comparison_in_request_scope(request: Any, metadata: object) -> bool:
    """True when every dataset of a stored comparison is in the request scope."""
    if not isinstance(metadata, dict):
        return False
    stored_ids = metadata.get("comparison_datasets")
    if not isinstance(stored_ids, list) or not stored_ids:
        return False
    return _datasets_in_request_scope(request, stored_ids)


# =============================================================================
# Standalone helper functions for Temporal activities
# =============================================================================


def _process_other_datasets_impl(
    base_val,
    col_name,
    og_cell,
    columns_lookup,
    data_by_dataset,
    ds,
    dynamic_sources,
    i,
):
    """Standalone implementation of process_other_datasets for Temporal activities."""
    try:
        close_old_connections()
        ds_id = str(ds.id)
        if ds_id in data_by_dataset and base_val in data_by_dataset[ds_id]:
            cells_dict = data_by_dataset[ds_id][base_val]
            cell = cells_dict.get(col_name)
            if cell:
                col_obj = columns_lookup.get((ds.id, col_name)) or Column.objects.get(
                    dataset=ds, name=col_name
                )
                if col_obj.source in dynamic_sources:
                    return None
                value_infos = json.loads(cell.value_infos) if cell.value_infos else {}
                metadata = {}
                if isinstance(value_infos, dict):
                    metadata = value_infos.get("metadata") or {}
                    if isinstance(metadata, str):
                        metadata = json.loads(metadata)
                diff_value = None
                cell_value = cell.value
                included_sources = [
                    SourceChoices.EXTRACTED_JSON.value,
                    SourceChoices.CLASSIFICATION.value,
                    SourceChoices.EXTRACTED_ENTITIES.value,
                    SourceChoices.API_CALL.value,
                    SourceChoices.PYTHON_CODE.value,
                    SourceChoices.VECTOR_DB.value,
                    SourceChoices.CONDITIONAL.value,
                    SourceChoices.OTHERS.value,
                    SourceChoices.RUN_PROMPT.value,
                ]
                if (
                    not (i == 0 or "-reason" in col_name)
                    and (col_obj.source in included_sources)
                    and (
                        col_obj.data_type
                        not in [
                            DataTypeChoices.AUDIO.value,
                            DataTypeChoices.IMAGE.value,
                        ]
                    )
                ):
                    diff_value = get_diff(og_cell.value, cell.value)
                return {
                    "col_id": str(col_obj.id),
                    "cell_id": str(cell.id),
                    "cell_value": cell_value,
                    "cell_diff_value": diff_value,
                    "status": cell.status,
                    "value_infos": value_infos,
                    "metadata": metadata,
                    "cell_row_id": str(cell.row_id),
                }
        return None
    finally:
        close_old_connections()


def _prepare_compare_dataset_impl(
    dataset_id,
    common_base_values,
    base_column_name,
    data_by_dataset,
    comparison_datasets,
    columns_lookup,
    main_base_column,
    common_columns,
    compare_id,
    column_config,
    dataset_info,
    dynamic_sources,
):
    """Standalone implementation of prepare_compare_dataset for Temporal activities."""
    try:
        close_old_connections()
        # Build table rows using pre-fetched data
        table = []
        main_ds_id = str(dataset_id)
        metadata_path = get_compare_metadata_path(compare_id)
        os.makedirs(get_compare_local_dir(compare_id), exist_ok=True)
        with open(metadata_path, "w") as f:
            json.dump(
                {
                    "status": "processing",
                    "total_rows": len(common_base_values),
                    "total_pages": (len(common_base_values) + 9) // 10,
                    "total_processed": 0,
                    "dataset_info": dataset_info,
                    "base_column_name": base_column_name,
                    "base_dataset_id": main_ds_id,
                    "comparison_datasets": [
                        str(comparison_dataset.id)
                        for comparison_dataset in comparison_datasets
                    ],
                    "common_column_names": list(
                        common_columns.union({base_column_name})
                    ),
                },
                f,
                indent=4,
            )
            f.truncate()

        last_index_processed = None
        rowid_in_file = {}
        for index, base_val in enumerate(common_base_values):
            row_data = {"row_id": str(uuid.uuid4())}
            if (
                main_ds_id in data_by_dataset
                and base_val in data_by_dataset[main_ds_id]
            ):
                main_cells = data_by_dataset[main_ds_id][base_val]
                main_cell = main_cells.get(base_column_name)
                if main_cell:
                    value_infos = (
                        json.loads(main_cell.value_infos)
                        if main_cell.value_infos
                        else {}
                    )
                    metadata = value_infos.get("metadata") or {}
                    if isinstance(metadata, str):
                        metadata = json.loads(metadata)
                    row_data[str(main_base_column.id)] = {
                        "cell_value": main_cell.value,
                        "status": main_cell.status,
                        "value_infos": value_infos,
                        "metadata": metadata,
                        "cell_row_id": str(main_cell.row_id),
                    }

            for col_name in common_columns:
                main_cells = data_by_dataset[main_ds_id][base_val]
                og_cell = main_cells.get(col_name)

                with ThreadPoolExecutor(max_workers=10) as executor:
                    futures = []
                    for i, ds in enumerate(comparison_datasets):
                        future = executor.submit(
                            _process_other_datasets_impl,
                            base_val,
                            col_name,
                            og_cell,
                            columns_lookup,
                            data_by_dataset,
                            ds,
                            dynamic_sources,
                            i,
                        )
                        futures.append(future)

                    for future in as_completed(futures):
                        try:
                            result = future.result()
                            if result is not None:
                                row_data[result.pop("col_id")] = result
                        except Exception as e:
                            logger.exception(
                                f"Error in processing other datasets: {str(e)}"
                            )

            table.append(row_data)
            if index % 10 == 0 and index != 0:
                compare_json = {
                    "column_config": column_config,
                    "table": table[index - 10 : index],
                }

                logger.info(f"Writing page {index // 10} to file")
                rowid_in_file.update(
                    {
                        str(table["row_id"]): f"page_{index // 10}"
                        for table in compare_json["table"]
                    }
                )
                upload_compare_json_to_s3(
                    compare_id=compare_id,
                    compare_json=compare_json,
                    page_name=f"page_{index // 10}.json",
                )

                with open(metadata_path, "r+") as f:
                    metadata = json.load(f)
                    metadata["total_processed"] = index // 10
                    metadata["file_row_ids"] = rowid_in_file
                    f.seek(0)
                    json.dump(metadata, f, indent=4)
                    f.truncate()

                last_index_processed = index

        lo = last_index_processed if last_index_processed is not None else 0
        leftover_compare_json = {"column_config": column_config, "table": table[lo:]}
        rowid_in_file.update(
            {
                str(table["row_id"]): f"page_{index // 10 + 1}"
                for table in leftover_compare_json["table"]
            }
        )

        if leftover_compare_json:
            upload_compare_json_to_s3(
                compare_id=compare_id,
                compare_json=leftover_compare_json,
                page_name=f"page_{(index // 10) + 1}.json",
            )

        with open(metadata_path, "r+") as f:
            metadata = json.load(f)
            metadata["status"] = "completed"
            metadata["total_processed"] = len(common_base_values) // 10
            metadata["file_row_ids"] = rowid_in_file
            f.seek(0)
            json.dump(metadata, f, indent=4)
            f.truncate()

    except Exception as e:
        logger.exception(f"Error in preparing compare dataset: {str(e)}")
    finally:
        close_old_connections()


@row_activity_requests
class AddRowsFromFile(CreateAPIView):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]
    parser_classes = (MultiPartParser, FormParser, JSONParser)

    @staticmethod
    def _media_resolver(dataset_id):
        # Cache prepared values, not just URLs: equal input URLs historically
        # produced independent storage keys for different cells.
        values = {}
        # Per-import validation budget. SSRF is still enforced downstream
        # at actual GET time by _ssrf_safe_get inside upload_*_to_s3; the
        # HEAD is only a pre-flight nicety, so we skip it after N calls or
        # when the URL points at our own S3 (upload_*_to_s3 no-op-links).
        _MAX_VALIDATIONS = 100
        validations_used = [0]
        budget_exhausted_logged = [False]

        def _maybe_validate(url_value, file_type):
            if DatatypeConverter._is_own_s3_url(url_value):
                return
            if validations_used[0] >= _MAX_VALIDATIONS:
                if not budget_exhausted_logged[0]:
                    logger.warning(
                        "add_rows_validation_budget_exhausted",
                        budget=_MAX_VALIDATIONS,
                        dataset_id=str(dataset_id),
                    )
                    budget_exhausted_logged[0] = True
                return
            # Count the attempt BEFORE the call so a slow external host
            # can't blow the budget by returning errors — otherwise the
            # counter never advances and every row pays the full timeout.
            validations_used[0] += 1
            validate_file_url(url_value, file_type)

        def resolve(index, column, value):
            if (
                column.data_type
                not in (DataTypeChoices.IMAGE.value, DataTypeChoices.AUDIO.value)
                or not value
            ):
                return str(value)
            cache_key = (index, column.name, column.data_type)
            if cache_key not in values:
                kind = column.data_type
                # The two uploaders take different optional arguments; both are
                # called with the same three here.
                upload: Callable[..., Any]
                if kind == DataTypeChoices.IMAGE.value:
                    prefix, upload = "images", upload_image_to_s3
                else:
                    prefix, upload = "audio", upload_audio_to_s3
                try:
                    _maybe_validate(str(value), kind)
                    key = f"{prefix}/{dataset_id}/{uuid.uuid4()}"
                    values[cache_key] = upload(
                        str(value), os.getenv("S3_FOR_DATA"), key
                    )
                except Exception:
                    logger.exception(
                        "add_rows_media_upload_failed",
                        media_kind=kind,
                        dataset_id=str(dataset_id),
                    )
                    values[cache_key] = None
            return values[cache_key]

        return resolve

    @staticmethod
    def _import_columns(dataset, column_types):
        existing = list(Column.objects.filter(dataset=dataset, deleted=False))
        existing_names = set()
        for column in existing:
            if column.name in existing_names and column.name in column_types:
                raise Column.MultipleObjectsReturned(column.name)
            existing_names.add(column.name)
        new_columns = [
            Column(
                dataset=dataset,
                name=name,
                data_type=data_type,
                source=SourceChoices.OTHERS.value,
            )
            for name, data_type in column_types.items()
            if name not in existing_names
        ]
        # Match the order of a fresh Column queryset after adding columns.
        excluded = {
            SourceChoices.EXPERIMENT.value,
            SourceChoices.EXPERIMENT_EVALUATION.value,
            SourceChoices.EXPERIMENT_EVALUATION_TAGS.value,
        }
        columns = [
            *reversed(new_columns),
            *(col for col in existing if col.source not in excluded),
        ]
        return columns, new_columns

    @classmethod
    @primary_required
    @transaction.atomic
    def _write_import(cls, dataset, data, column_types, resolve, prepared):
        batch_size = 1000
        # Serialize appends without blocking FK checks for unrelated Cell inserts.
        dataset = Dataset.objects.select_for_update(of=("self",), no_key=True).get(
            pk=dataset.pk, organization_id=dataset.organization_id
        )
        columns, new_columns = cls._import_columns(dataset, column_types)
        pending = [
            col
            for col in columns
            if col.name in column_types
            and col.data_type
            in (DataTypeChoices.IMAGE.value, DataTypeChoices.AUDIO.value)
            and (col.name, col.data_type) not in prepared
        ]
        if pending:
            # Reject invalid headers before writing any media to storage.
            for column in new_columns:
                column.full_clean()
            return pending
        for column in new_columns:
            column.save(force_insert=True)
            dataset.column_order.append(str(column.pk))
            dataset.column_config[str(column.pk)] = {
                "is_visible": True,
                "is_frozen": None,
            }
            row_ids = (
                Row.objects.filter(dataset=dataset)
                .order_by()
                .values_list("pk", flat=True)
            )
            batch = []
            for row_id in row_ids.iterator(chunk_size=batch_size):
                batch.append(
                    Cell(
                        dataset_id=dataset.pk,
                        column_id=column.pk,
                        row_id=row_id,
                        value="",
                    )
                )
                if len(batch) == batch_size:
                    Cell.objects.bulk_create(batch)
                    batch.clear()
            if batch:
                Cell.objects.bulk_create(batch)
        if new_columns:
            dataset.save()

        last_order = (
            Row.all_objects.filter(dataset=dataset)
            .order_by("-order")
            .values_list("order", flat=True)
            .first()
        )
        next_order = 0 if last_order is None else last_order + 1
        # Limit the number of live ORM instances even for very wide datasets.
        for start in range(0, len(data), batch_size):
            frame = data.iloc[start : start + batch_size]
            rows = [
                Row(dataset_id=dataset.pk, order=next_order + index)
                for index in frame.index
            ]
            Row.objects.bulk_create(rows)
            cells = []
            for new_row, (index, record) in zip(rows, frame.iterrows(), strict=True):
                for column in columns:
                    value = resolve(index, column, record.get(column.name))
                    cells.append(
                        Cell(
                            dataset_id=dataset.pk,
                            column_id=column.pk,
                            row_id=new_row.pk,
                            value=value,
                        )
                    )
                    if len(cells) == batch_size:
                        Cell.objects.bulk_create(cells)
                        cells.clear()
            if cells:
                Cell.objects.bulk_create(cells)
        return []

    @validated_request(
        request_serializer=AddRowsFromFileRequestSerializer,
        responses={
            200: DevelopDatasetMessageResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
    )
    def post(self, request, *args, **kwargs):
        try:
            file = request.validated_data.get("file")
            dataset_id = request.validated_data.get("dataset_id")
            organization = (
                getattr(request, "organization", None) or request.user.organization
            )

            if not file:
                return self._gm.bad_request(get_error_message("NO_FILE_UPLOADED"))

            dataset = _request_dataset_queryset(request).filter(id=dataset_id).first()
            if not dataset:
                return self._gm.not_found(get_error_message("DATASET_NOT_FOUND"))

            from model_hub.constants import MAX_FILE_SIZE_BYTES, MAX_FILE_SIZE_MB
            from model_hub.views.utils.dataset_import_refusals import (
                is_supported_import_file,
                too_large_refusal,
                unsupported_file_refusal,
            )

            if file.size > MAX_FILE_SIZE_BYTES:
                return too_large_refusal(
                    f"File size exceeds the {MAX_FILE_SIZE_MB} MB limit",
                    MAX_FILE_SIZE_MB,
                )

            # Process the file
            data, error = FileProcessor.process_file(file_obj=file)

            if error:
                if not is_supported_import_file(file.name):
                    return unsupported_file_refusal(error)
                return self._gm.bad_request(error)

            from model_hub.services.file_import_limits import check_import_shape

            data.columns = data.columns.str.strip()
            try:
                check_import_shape(data)
            except ValueError as exc:
                return self._gm.bad_request(str(exc))

            data = data.map(lambda x: x.strip() if isinstance(x, str) else x)
            # The dataset's declared transformations run before the schema check.
            data = transform_imported_frame(dataset, data)
            # Validate the entire import before billing or dataset writes.
            from model_hub.services.dataset_schema import user_columns

            # Match the missing-cell fallback without changing source columns or values.
            validation_data = data.copy()
            for column in user_columns(dataset):
                if column.name not in validation_data.columns:
                    validation_data[column.name] = ""
            if refusal := imported_rows_refusal(request, dataset, validation_data):
                return refusal

            # --- Row Limit Check Start ---
            new_rows_count = data.shape[0]
            existing_rows_count = Row.objects.filter(
                dataset=dataset, deleted=False
            ).count()
            # total_rows_allowed = get_number_of_rows_allowed(organization)

            if log_and_deduct_cost_for_resource_request is not None:
                call_log_row = log_and_deduct_cost_for_resource_request(
                    organization,
                    api_call_type=APICallTypeChoices.ROW_ADD.value,
                    config={"total_rows": existing_rows_count + new_rows_count},
                    workspace=request.workspace,
                )
                if (
                    call_log_row is None
                    or call_log_row.status == APICallStatusChoices.RESOURCE_LIMIT.value
                ):
                    return dataset_row_limit_reached_response(ROW_LIMIT_REACHED_MESSAGE)
                call_log_row.status = APICallStatusChoices.SUCCESS.value
                call_log_row.save()
            # --- Row Limit Check End ---

            data = data.reset_index(drop=True)

            excluded_sources = [
                SourceChoices.EXPERIMENT.value,
                SourceChoices.EXPERIMENT_EVALUATION.value,
                SourceChoices.EXPERIMENT_EVALUATION_TAGS.value,
            ]
            existing_all_columns = {
                column.name: column for column in Column.objects.filter(dataset=dataset)
            }
            existing_writable = list(
                Column.objects.filter(dataset=dataset, deleted=False).exclude(
                    source__in=excluded_sources
                )
            )
            new_column_specs = []
            seen_new_columns = set()
            for column_name in data.columns:
                if (
                    column_name not in existing_all_columns
                    and column_name not in seen_new_columns
                ):
                    seen_new_columns.add(column_name)
                    new_column_specs.append(
                        (column_name, determine_data_type(data[column_name]))
                    )

            target_column_specs = [
                (column.name, column.data_type) for column in existing_writable
            ] + new_column_specs

            # Per-import validation budget. SSRF is still enforced downstream
            # at actual GET time by _ssrf_safe_get inside upload_*_to_s3; the
            # HEAD is only a pre-flight nicety, so we skip it after N calls or
            # when the URL points at our own S3 (upload_*_to_s3 no-op-links).
            _MAX_VALIDATIONS = 100
            validations_used = [0]
            budget_exhausted_logged = [False]

            def _maybe_validate(url_value, file_type):
                if DatatypeConverter._is_own_s3_url(url_value):
                    return
                if validations_used[0] >= _MAX_VALIDATIONS:
                    if not budget_exhausted_logged[0]:
                        logger.warning(
                            "add_rows_validation_budget_exhausted",
                            budget=_MAX_VALIDATIONS,
                            dataset_id=str(dataset_id),
                        )
                        budget_exhausted_logged[0] = True
                    return
                # Count the attempt BEFORE the call so a slow external host
                # can't blow the budget by returning errors — otherwise the
                # counter never advances and every row pays the full timeout.
                validations_used[0] += 1
                validate_file_url(url_value, file_type)

            prepared_rows = []
            upload_errors = {}
            uploaded = []

            for index, row in data.iterrows():
                row_number = index + 1
                prepared_cells = {}

                for column_name, data_type in target_column_specs:
                    try:
                        value = row[column_name]
                    except KeyError:
                        value = ""

                    has_media_value = not is_empty_cell_value(value) and not (
                        isinstance(value, float) and math.isnan(value)  # noqa: F405
                    )
                    cell_value_infos = None

                    if data_type == DataTypeChoices.IMAGE.value:
                        if has_media_value:
                            try:
                                _maybe_validate(str(value), "image")

                                # Generate a unique image key using dataset_id
                                image_key = f"images/{dataset_id}/{uuid.uuid4()}"
                                # Upload to S3 and get URL
                                image_url = upload_image_to_s3(
                                    str(value), os.getenv("S3_FOR_DATA"), image_key
                                )
                                _record_media_upload(uploaded, image_url, image_key)
                                cell_value = image_url
                            except Exception as e:
                                logger.error(f"Error uploading image: {str(e)}")  # noqa: G004
                                upload_errors[f"Row {row_number}, {column_name}"] = [
                                    _media_upload_failure_message("image", e)
                                ]
                                continue
                        else:
                            cell_value = ""

                    elif data_type == DataTypeChoices.AUDIO.value:
                        if has_media_value:
                            try:
                                _maybe_validate(str(value), "audio")

                                audio_key = f"audio/{dataset_id}/{uuid.uuid4()}"
                                audio_url = upload_audio_to_s3(
                                    str(value), os.getenv("S3_FOR_DATA"), audio_key
                                )
                                _record_media_upload(uploaded, audio_url, audio_key)
                                cell_value = audio_url
                            except Exception as e:
                                logger.exception(
                                    f"Error in uploading audio to s3: {str(e)}"  # noqa: G004
                                )
                                upload_errors[f"Row {row_number}, {column_name}"] = [
                                    _media_upload_failure_message("audio", e)
                                ]
                                continue
                        else:
                            cell_value = ""

                    elif data_type == DataTypeChoices.DOCUMENT.value:
                        if has_media_value:
                            try:
                                _maybe_validate(str(value), "document")

                                doc_key = f"documents/{dataset_id}/{uuid.uuid4()}"
                                doc_url = upload_document_to_s3(
                                    str(value),
                                    bucket_name=os.getenv("S3_FOR_DATA"),
                                    object_key=doc_key,
                                )
                                _record_media_upload(uploaded, doc_url, doc_key)
                                cell_value = doc_url
                                cell_value_infos = json.dumps(
                                    {
                                        "document_name": str(value)[:400],
                                        "document_url": doc_url,
                                    }
                                )
                            except Exception as e:
                                logger.error(f"Error uploading document: {str(e)}")  # noqa: G004
                                upload_errors[f"Row {row_number}, {column_name}"] = [
                                    _media_upload_failure_message("document", e)
                                ]
                                continue
                        else:
                            cell_value = ""

                    else:
                        cell_value = str(value)

                    prepared_cells[column_name] = (cell_value, cell_value_infos)

                prepared_rows.append(prepared_cells)

            if upload_errors:
                discard_stored(uploaded)
                return self._gm.bad_request(upload_errors)

            try:
                with transaction.atomic():
                    column_order = list(dataset.column_order or [])
                    column_config = dict(dataset.column_config or {})
                    added = False
                    for column_name, data_type in new_column_specs:
                        added = True
                        column = Column.objects.create(
                            id=uuid.uuid4(),
                            name=column_name,
                            data_type=data_type,
                            source=SourceChoices.OTHERS.value,
                            dataset=dataset,
                        )

                        column_order.append(str(column.id))

                        column_config[str(column.id)] = {
                            "is_visible": True,
                            "is_frozen": None,
                        }

                        rows = Row.objects.filter(dataset=dataset, deleted=False)

                        batch_size = 1000
                        batch = []

                        for existing_row in rows:
                            batch.append(
                                Cell(
                                    id=uuid.uuid4(),
                                    dataset=dataset,
                                    column=column,
                                    row=existing_row,
                                    value="",
                                )
                            )

                            if len(batch) >= batch_size:
                                Cell.objects.bulk_create(batch)
                                batch = []

                        if batch:
                            Cell.objects.bulk_create(batch)

                    if added:
                        dataset.column_order = column_order
                        dataset.column_config = column_config
                        dataset.save()

                    columns = list(
                        Column.objects.filter(dataset=dataset, deleted=False).exclude(
                            source__in=excluded_sources
                        )
                    )

                    last_row = (
                        Row.all_objects.filter(dataset=dataset)
                        .order_by("-order")
                        .first()
                    )
                    max_order = last_row.order if last_row else -1

                    for index, prepared_cells in enumerate(prepared_rows):
                        new_row = Row.objects.create(
                            id=str(uuid.uuid4()),
                            dataset=dataset,
                            order=max_order + 1 + index,
                        )
                        for column in columns:
                            cell_value, cell_value_infos = prepared_cells[column.name]
                            cell_kwargs = {
                                "id": uuid.uuid4(),
                                "dataset": dataset,
                                "column": column,
                                "row": new_row,
                                "value": cell_value,
                            }
                            if cell_value_infos is not None:
                                cell_kwargs["value_infos"] = cell_value_infos
                            Cell.objects.create(**cell_kwargs)
            except Exception:
                discard_stored(uploaded)
                raise

            # insert_embeddings_task.delay(
            #     dataset_id=dataset_id,
            #     column_ids=[
            #         column.id
            #         for column in columns
            #         if column.data_type
            #         in [DataTypeChoices.IMAGE.value, DataTypeChoices.AUDIO.value]
            #     ],
            # )

            return self._gm.success_response(
                f"{data.shape[0]} Row(s) added successfully"
            )
        except Exception as e:
            logger.exception(f"Error in adding the rows from file: {str(e)}")
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_ADD_ROWS_FROM_FILE")
            )


@row_activity_requests
class CloneDatasetView(APIView):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]
    parser_classes = (MultiPartParser, FormParser, JSONParser)

    @validated_request(
        request_serializer=CloneDatasetRequestSerializer,
        responses={
            200: DatasetCopyResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
            503: DatasetLimitCheckFailedErrorSerializer,
        },
    )
    def post(self, request, dataset_id, *args, **kwargs):
        try:
            source_dataset = (
                _request_dataset_queryset(request).filter(id=dataset_id).first()
            )
            if not source_dataset:
                return self._gm.not_found("Dataset not found")
            refusal = dataset_import_refusal(source_dataset)
            if refusal is not None:
                return refusal
            if log_and_deduct_cost_for_resource_request is not None:
                call_log_row_entry = log_and_deduct_cost_for_resource_request(
                    organization=getattr(request, "organization", None)
                    or request.user.organization,
                    api_call_type=APICallTypeChoices.DATASET_ADD.value,
                    workspace=request.workspace,
                )
                refusal = dataset_add_refusal(call_log_row_entry)
                if refusal is not None:
                    return refusal
                call_log_row_entry.status = APICallStatusChoices.SUCCESS.value
                call_log_row_entry.save()
            from model_hub.validators.dataset_validators import (
                available_dataset_copy_name,
                validate_dataset_name_unique,
            )

            # Explicit names retain validation/refusal semantics. The list and
            # header send no name, so repeated copies get a free default name.
            new_dataset_name = request.data.get("new_dataset_name")
            if new_dataset_name is None:
                new_dataset_name = available_dataset_copy_name(
                    source_dataset.name, _request_organization(request)
                )

            try:
                validate_dataset_name_unique(
                    new_dataset_name,
                    getattr(request, "organization", None) or request.user.organization,
                )
            except Exception as validation_err:
                return self._gm.bad_request(str(validation_err.detail[0]))

            # ------------------- Added Row Check -------------------
            row_count = Row.objects.filter(
                dataset=source_dataset, deleted=False
            ).count()
            if log_and_deduct_cost_for_resource_request is not None:
                call_log_row = log_and_deduct_cost_for_resource_request(
                    getattr(request, "organization", None) or request.user.organization,
                    api_call_type=APICallTypeChoices.ROW_ADD.value,
                    config={"total_rows": row_count},
                    workspace=request.workspace,
                )
                if (
                    call_log_row is None
                    or call_log_row.status == APICallStatusChoices.RESOURCE_LIMIT.value
                ):
                    return dataset_row_limit_reached_response(ROW_LIMIT_REACHED_MESSAGE)
                call_log_row.status = APICallStatusChoices.SUCCESS.value
                call_log_row.save()

            if source_dataset.dataset_config.get("eval_recommendations", None) is None:
                get_recommendations(source_dataset)

            # Create new dataset
            new_dataset_id = uuid.uuid4()
            new_dataset = Dataset.objects.create(
                id=new_dataset_id,
                name=new_dataset_name,
                organization=_request_organization(request),
                workspace=getattr(request, "workspace", None),
                model_type=source_dataset.model_type,
                dataset_config=source_dataset.dataset_config,
                user=request.user,
            )

            # Create a mapping of old column IDs to new column IDs
            column_id_mapping = {}

            # Clone only columns with source "OTHERS"
            for old_column in Column.objects.filter(
                dataset=source_dataset, deleted=False, source=SourceChoices.OTHERS.value
            ):
                new_column_id = uuid.uuid4()
                column_id_mapping[str(old_column.id)] = str(new_column_id)

                Column.objects.create(
                    id=new_column_id,
                    dataset=new_dataset,
                    name=old_column.name,
                    data_type=old_column.data_type,
                    source=SourceChoices.OTHERS.value,
                )

            # Update column_order with only the cloned column IDs
            if source_dataset.column_order:
                new_column_order = [
                    column_id_mapping.get(col_id)
                    for col_id in source_dataset.column_order
                    if column_id_mapping.get(col_id)
                ]
                new_dataset.column_order = new_column_order

            # Update column_config with only the cloned column IDs
            if source_dataset.column_config:
                new_column_config = {}
                for old_col_id, config in source_dataset.column_config.items():
                    new_col_id = column_id_mapping.get(old_col_id)
                    if new_col_id:
                        new_column_config[new_col_id] = config
                new_dataset.column_config = new_column_config

            new_dataset.save()

            # Create a mapping of old row IDs to new row IDs
            row_id_mapping = {}

            # Clone rows and cells
            for old_row in Row.objects.filter(dataset=source_dataset, deleted=False):
                new_row_id = uuid.uuid4()
                row_id_mapping[str(old_row.id)] = str(new_row_id)

                # Create new row
                new_row = Row.objects.create(
                    id=new_row_id, dataset=new_dataset, order=old_row.order
                )

                # Clone cells for this row (only for cloned columns)
                cells_to_create = []
                for old_cell in Cell.objects.filter(
                    row=old_row,
                    deleted=False,
                    column_id__in=[
                        uuid.UUID(col_id) for col_id in column_id_mapping.keys()
                    ],
                ):
                    new_column_id = column_id_mapping.get(str(old_cell.column_id))
                    if new_column_id:
                        cells_to_create.append(
                            Cell(
                                id=uuid.uuid4(),
                                dataset=new_dataset,
                                column_id=new_column_id,
                                row=new_row,
                                value=old_cell.value,
                                value_infos=old_cell.value_infos,
                                status=old_cell.status,
                            )
                        )

                # Bulk create cells for better performance
                if cells_to_create:
                    Cell.objects.bulk_create(cells_to_create)

            return self._gm.success_response(
                {
                    "message": "Dataset cloned successfully",
                    "dataset_id": str(new_dataset.id),
                    "dataset_name": new_dataset.name,
                }
            )

        except Exception as e:
            logger.exception(f"Error in cloning the dataset: {str(e)}")
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_CLONE_DATASET")
            )


@row_activity_requests
class AddAsNewDataset(APIView):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]
    parser_classes = (MultiPartParser, FormParser, JSONParser)

    @validated_request(
        request_serializer=AddAsNewDatasetRequestSerializer,
        responses={
            200: DatasetCopyResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
            503: DatasetLimitCheckFailedErrorSerializer,
        },
    )
    @transaction.atomic
    def post(self, request, *args, **kwargs):
        try:
            dataset_id = request.validated_data.get("dataset_id")
            _org = _request_organization(request)
            source_dataset = (
                _request_dataset_queryset(request).filter(id=dataset_id).first()
            )
            exp_dataset = False
            if not source_dataset:
                source_dataset = ExperimentDatasetTable.objects.filter(
                    _request_workspace_filter(
                        request,
                        "experiments_datasets_created__dataset__workspace",
                    ),
                    id=dataset_id,
                    deleted=False,
                    experiments_datasets_created__dataset__organization=_org,
                ).first()
                if not source_dataset:
                    return self._gm.not_found("Dataset not found")
                exp_dataset = True
            new_dataset_name = request.validated_data.get(
                "name", f"Copy of {source_dataset.name}"
            )
            raw_columns = request.validated_data.get("columns", {})
            if not isinstance(raw_columns, dict):
                return self._gm.bad_request(get_error_message("MISSING_COLUMN_MAPPING"))
            columns = {
                str(column_id): new_name for column_id, new_name in raw_columns.items()
            }

            if len(set(columns.values())) != len(columns.values()):
                return self._gm.bad_request(get_error_message("DUPLICATE_COLUMN_NAME"))

            if len(columns) < 1:
                return self._gm.bad_request(get_error_message("MISSING_COLUMN_MAPPING"))

            from model_hub.validators.dataset_validators import (
                validate_dataset_name_unique as _validate_name_unique,
            )

            try:
                _validate_name_unique(
                    new_dataset_name,
                    getattr(request, "organization", None) or request.user.organization,
                )
            except Exception as validation_err:
                return self._gm.bad_request(str(validation_err.detail[0]))

            if exp_dataset:
                experiment_columns = list(
                    source_dataset.columns.filter(id__in=columns.keys(), deleted=False)
                )
                if len(experiment_columns) != len(columns):
                    return self._gm.bad_request(get_error_message("COLUMN_NOT_FOUND"))
            else:
                source_columns = list(
                    Column.objects.filter(
                        id__in=columns.keys(),
                        dataset=source_dataset,
                        deleted=False,
                    )
                )
                if len(source_columns) != len(columns):
                    return self._gm.bad_request(get_error_message("COLUMN_NOT_FOUND"))
                source_columns_by_id = {
                    str(column.id): column for column in source_columns
                }

            if log_and_deduct_cost_for_resource_request is not None:
                call_log_row_entry = log_and_deduct_cost_for_resource_request(
                    organization=_org,
                    api_call_type=APICallTypeChoices.DATASET_ADD.value,
                    workspace=request.workspace,
                )
                refusal = dataset_add_refusal(call_log_row_entry)
                if refusal is not None:
                    return refusal
                call_log_row_entry.status = APICallStatusChoices.SUCCESS.value
                call_log_row_entry.save()

            # ------------------- Added Row Check -------------------
            # total_rows_allowed = get_number_of_rows_allowed(getattr(request, "organization", None) or request.user.organization)
            if not exp_dataset:
                row_count = Row.objects.filter(
                    dataset=source_dataset, deleted=False
                ).count()
                if log_and_deduct_cost_for_resource_request is not None:
                    call_log_row = log_and_deduct_cost_for_resource_request(
                        getattr(request, "organization", None)
                        or request.user.organization,
                        api_call_type=APICallTypeChoices.ROW_ADD.value,
                        config={"total_rows": row_count},
                        workspace=request.workspace,
                    )
                    if (
                        call_log_row is None
                        or call_log_row.status
                        == APICallStatusChoices.RESOURCE_LIMIT.value
                    ):
                        return dataset_row_limit_reached_response(
                            ROW_LIMIT_REACHED_MESSAGE
                        )
                    call_log_row.status = APICallStatusChoices.SUCCESS.value
                    call_log_row.save()
            # ---------------------------------------------------------

            # Create new dataset
            new_dataset_id = uuid.uuid4()
            if exp_dataset:
                model_type = ModelTypes.GENERATIVE_LLM.value
            else:
                model_type = source_dataset.model_type
            new_dataset = Dataset.objects.create(
                id=new_dataset_id,
                name=new_dataset_name,
                organization=_request_organization(request),
                workspace=getattr(request, "workspace", None),
                model_type=model_type,
                user=request.user,
            )
            if not exp_dataset:
                column_id_mapping = {}

                for col_id, new_name in columns.items():
                    old_column = source_columns_by_id[col_id]
                    new_column_id = uuid.uuid4()
                    column_id_mapping[str(old_column.id)] = str(new_column_id)

                    new_column = Column.objects.create(
                        id=new_column_id,
                        dataset=new_dataset,
                        name=new_name,
                        data_type=old_column.data_type,
                        source=SourceChoices.OTHERS.value,
                    )

                # Update column_order with only the cloned column IDs
                if source_dataset.column_order:
                    new_column_order = [
                        column_id_mapping.get(col_id)
                        for col_id in source_dataset.column_order
                        if column_id_mapping.get(col_id)
                    ]
                    new_dataset.column_order = new_column_order

                # Update column_config with only the cloned column IDs
                if source_dataset.column_config:
                    new_column_config = {}
                    for old_col_id, config in source_dataset.column_config.items():
                        new_col_id = column_id_mapping.get(old_col_id)
                        if new_col_id:
                            new_column_config[new_col_id] = config
                    new_dataset.column_config = new_column_config

                new_dataset.save()

                # Create a mapping of old row IDs to new row IDs
                row_id_mapping = {}

                # Clone rows and cells
                for old_row in Row.objects.filter(
                    dataset=source_dataset, deleted=False
                ):
                    new_row_id = uuid.uuid4()
                    row_id_mapping[str(old_row.id)] = str(new_row_id)

                    # Create new row
                    new_row = Row.objects.create(
                        id=new_row_id, dataset=new_dataset, order=old_row.order
                    )

                    # Clone cells for this row (only for cloned columns)
                    cells_to_create = []
                    for old_cell in Cell.objects.filter(
                        row=old_row,
                        deleted=False,
                        column_id__in=[
                            uuid.UUID(col_id) for col_id in column_id_mapping.keys()
                        ],
                    ):
                        new_column_id = column_id_mapping.get(str(old_cell.column_id))
                        if new_column_id:
                            cells_to_create.append(
                                Cell(
                                    id=uuid.uuid4(),
                                    dataset=new_dataset,
                                    column_id=new_column_id,
                                    row=new_row,
                                    value=old_cell.value,
                                    value_infos=old_cell.value_infos,
                                )
                            )

                    # Bulk create cells for better performance
                    if cells_to_create:
                        Cell.objects.bulk_create(cells_to_create)

                get_recommendations(new_dataset)

            else:
                list(source_dataset.columns.all())
                experiment = (
                    source_dataset.experiments_datasets_created.filter(
                        dataset__organization=_org,
                        deleted=False,
                    )
                    .filter(_request_workspace_filter(request, "dataset__workspace"))
                    .first()
                )
                if experiment is None:
                    raise OptimizerCopyRefused
                source_dataset_ids = {experiment.dataset_id}
                if experiment.snapshot_dataset_id:
                    source_dataset_ids.add(experiment.snapshot_dataset_id)
                # A legacy NULL-workspace source can have a default-workspace snapshot.
                # Admit each independently, then bind reads to each exact ownership.
                source_datasets = list(
                    Dataset.no_workspace_objects.filter(
                        _request_workspace_filter(request),
                        id__in=source_dataset_ids,
                        organization=_org,
                        deleted=False,
                    )
                )
                if {dataset.id for dataset in source_datasets} != source_dataset_ids:
                    raise OptimizerCopyRefused
                source_scope = Q(dataset_id__in=[])
                for admitted_dataset in source_datasets:
                    source_scope |= Q(
                        dataset_id=admitted_dataset.id,
                        dataset__organization_id=admitted_dataset.organization_id,
                        dataset__workspace_id=admitted_dataset.workspace_id,
                        dataset__deleted=False,
                    )
                source_column_ids = {column.id for column in experiment_columns}
                admitted_column_ids = set(
                    Column.no_workspace_objects.filter(
                        source_scope, id__in=source_column_ids, deleted=False
                    ).values_list("id", flat=True)
                )
                if admitted_column_ids != source_column_ids:
                    raise OptimizerCopyRefused
                source_prompts = RunPrompter.no_workspace_objects.filter(
                    source_scope, deleted=False
                )
                user_eval_metric = list(experiment.user_eval_template_ids.all())
                total_columns = []
                for metric in user_eval_metric:
                    runner = EvaluationRunner(
                        user_eval_metric_id=metric.id,
                        is_only_eval=True,
                        format_output=True,
                    )
                    user_eval = UserEvalMetric.objects.get(id=metric.id)
                    cols_used = runner._get_all_column_ids_being_used(
                        user_eval_metric=user_eval
                    )
                    total_columns.extend(cols_used)

                total_columns.append(experiment.column.id)
                if experiment.column.source == SourceChoices.RUN_PROMPT.value:
                    run_prompt = source_prompts.get(id=experiment.column.source_id)
                    total_columns.extend(
                        optimizer_column_references(run_prompt.messages)
                    )

                column_id_mapping = {}
                row_id_mapping = {}
                row_order = 0
                column_order = []
                column_config = {}

                def handle_run_prompt(source_id, dataset):
                    source_run_prompter = source_prompts.get(id=source_id)

                    run_prompt_obj = RunPrompter.objects.create(
                        dataset=dataset,
                        **{
                            **model_to_dict(
                                source_run_prompter,
                                exclude=[
                                    "id",
                                    "dataset",
                                    "organization",
                                    "workspace",
                                    "tools",
                                ],
                            ),
                            "organization": dataset.organization,
                            "workspace": dataset.workspace,
                        },
                    )

                    run_prompt_obj.tools.set(source_run_prompter.tools.all())

                    run_prompt_obj.save()
                    return run_prompt_obj.id

                def handle_evaluation(binding_id, dataset):
                    source_binding = UserEvalMetric.objects.get(id=binding_id)
                    # The copy is in the new dataset's workspace: it keeps the
                    # eval group only when the group is in that organization
                    # and workspace too.
                    eval_group_id = source_binding.eval_group_id
                    if not EvalGroup.no_workspace_objects.filter(
                        id=eval_group_id,
                        organization_id=dataset.organization_id,
                        workspace_id=dataset.workspace_id,
                    ).exists():
                        eval_group_id = None
                    # model_to_dict gives foreign keys as ids, which create()
                    # refuses: pass each one as an instance or by its *_id name.
                    return UserEvalMetric.objects.create(
                        dataset=dataset,
                        **{
                            **model_to_dict(
                                source_binding,
                                exclude=[
                                    "id",
                                    "dataset",
                                    "organization",
                                    "workspace",
                                    "config",
                                    "template",
                                    "pinned_version",
                                    "eval_group",
                                    "user",
                                ],
                            ),
                            "organization": getattr(request, "organization", None)
                            or request.user.organization,
                            "workspace": dataset.workspace,
                            "template": source_binding.template,
                            "pinned_version_id": source_binding.pinned_version_id,
                            "eval_group_id": eval_group_id,
                            "config": source_binding.config,
                            "user": request.user,
                        },
                    ).id

                source_handlers = {
                    SourceChoices.RUN_PROMPT.value: handle_run_prompt,
                    SourceChoices.EVALUATION.value: handle_evaluation,
                    SourceChoices.EXPERIMENT_EVALUATION.value: lambda source_id, dataset: (
                        handle_evaluation(source_id.split("-sourceid-")[1], dataset)
                    ),
                }

                for column in experiment_columns:
                    new_column_id = uuid.uuid4()
                    column_id_mapping[str(column.id)] = str(new_column_id)
                    new_column = Column.objects.create(
                        id=new_column_id,
                        dataset=new_dataset,
                        source=(
                            column.source
                            if column.source
                            not in [SourceChoices.EXPERIMENT_EVALUATION.value]
                            else SourceChoices.EVALUATION.value
                        ),
                        source_id=(
                            source_handlers[column.source](
                                column.source_id, new_dataset
                            )
                            if column.source
                            in [
                                SourceChoices.RUN_PROMPT.value,
                                SourceChoices.EVALUATION.value,
                                SourceChoices.EXPERIMENT_EVALUATION.value,
                            ]
                            else None
                        ),
                        name=columns.get(str(column.id)),
                        **{
                            k: v
                            for k, v in model_to_dict(column).items()
                            if k not in ["id", "dataset", "source_id", "source", "name"]
                        },
                    )
                    column_order.append(str(new_column.id))
                    column_config[str(column.id)] = {
                        "is_visible": True,
                        "is_frozen": None,
                    }

                    logger.info(f"Created column: {column.name}")

                for column in experiment_columns:
                    if column.source == SourceChoices.RUN_PROMPT.value:
                        from model_hub.views.run_prompt import (
                            _run_prompt_columns_belong_to_dataset,
                        )

                        new_column = Column.objects.get(
                            id=column_id_mapping[str(column.id)], dataset=new_dataset
                        )
                        run_prompt_col = RunPrompter.no_workspace_objects.get(
                            id=new_column.source_id,
                            dataset=new_dataset,
                            organization_id=new_dataset.organization_id,
                            workspace_id=new_dataset.workspace_id,
                        )
                        new_messages = remap_optimizer_messages(
                            run_prompt_col.messages, column_id_mapping
                        )
                        if not _run_prompt_columns_belong_to_dataset(
                            new_messages, new_dataset
                        ):
                            raise OptimizerCopyRefused
                        run_prompt_col.messages = new_messages
                        run_prompt_col.save(update_fields=["messages"])

                    elif column.source in [
                        SourceChoices.EVALUATION.value,
                        SourceChoices.EXPERIMENT_EVALUATION.value,
                    ]:
                        new_column = Column.objects.get(
                            id=column_id_mapping[str(column.id)]
                        )
                        user_eval_col = UserEvalMetric.objects.get(
                            id=new_column.source_id
                        )
                        config = user_eval_col.config
                        new_mapping_column_ids = {}
                        mapping_column_ids_initial = config.get("mapping", {})
                        for key in mapping_column_ids_initial.keys():
                            vals = mapping_column_ids_initial[key]
                            if isinstance(vals, list):
                                new_vals = []
                                for col_id in vals:
                                    new_col_id = column_id_mapping[str(col_id)]
                                    new_vals.append(new_col_id)
                            else:
                                new_vals = column_id_mapping[str(vals)]

                            new_mapping_column_ids.update({key: new_vals})

                        deterministic_column_ids = config.get("config", {}).get(
                            "input", []
                        )
                        deterministic_column_ids = [
                            column_id.strip() for column_id in deterministic_column_ids
                        ]
                        deterministic_column_ids = [
                            column_id.replace("{{", "").replace("}}", "")
                            for column_id in deterministic_column_ids
                        ]
                        new_deteministic_column_ids = []
                        for det_column_id in deterministic_column_ids:
                            new_deteministic_column_ids.append(
                                "{{" + column_id_mapping[str(det_column_id)] + "}}"
                            )

                        if new_mapping_column_ids:
                            config["mapping"] = new_mapping_column_ids

                        if deterministic_column_ids:
                            config["input"] = new_deteministic_column_ids

                        logger.info(
                            f"Updated column mapping and deterministic columns: {config}"
                        )
                        user_eval_col.config = config
                        user_eval_col.save()

                for column in experiment_columns:
                    for cell in column.cell_set.filter(
                        deleted=False, row__deleted=False, column__deleted=False
                    ):
                        if cell.row.deleted is False and cell.column.deleted is False:
                            if str(cell.row.id) not in row_id_mapping:
                                new_row_id = uuid.uuid4()
                                row_id_mapping[str(cell.row.id)] = str(new_row_id)
                                Row.objects.create(
                                    id=new_row_id, dataset=new_dataset, order=row_order
                                )
                                row_order += 1

                            Cell.objects.create(
                                id=uuid.uuid4(),
                                row_id=row_id_mapping[str(cell.row.id)],
                                column_id=column_id_mapping[str(cell.column.id)],
                                dataset=new_dataset,
                                **{
                                    k: v
                                    for k, v in model_to_dict(cell).items()
                                    if k not in ["id", "row", "column", "dataset"]
                                },
                            )

                get_recommendations(new_dataset)
                new_dataset.column_order = column_order
                new_dataset.column_config = column_config
                new_dataset.save(update_fields=["column_order", "column_config"])

            # insert_embeddings_task.delay(dataset_id=str(new_dataset.id))
            return self._gm.success_response(
                {
                    "message": "Created New Dataset Successsfully",
                    "dataset_id": str(new_dataset.id),
                    "dataset_name": new_dataset.name,
                }
            )

        except (OptimizerCopyRefused, RunPrompter.DoesNotExist):
            transaction.set_rollback(True)
            return self._gm.not_found("Column or dataset not found")
        except Exception as e:
            transaction.set_rollback(True)
            logger.exception(f"Error in Adding as New Dataset: {str(e)}")
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_CLONE_DATASET")
            )


class ColumnConfigView(APIView):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    @swagger_auto_schema(
        responses={200: ColumnConfigResponseSerializer, **MODEL_HUB_ERROR_RESPONSES}
    )
    def get(self, request, column_id):
        column = get_object_or_404(_request_column_queryset(request), id=column_id)

        if column.source == SourceChoices.EXPERIMENT.value:
            config = self.get_experiment_config(column)
        elif column.source == SourceChoices.OPTIMISATION.value:
            config = self.get_optimization_config(column)
        elif column.source == SourceChoices.RUN_PROMPT.value:
            config = self.get_run_prompt_config(column)
        elif column.source == SourceChoices.EVALUATION.value:
            config = self.get_evaluation_config(column)
        elif column.source == SourceChoices.EXPERIMENT_EVALUATION.value:
            config = self.get_experiment_evaluation_config(column)
        elif column.source == SourceChoices.OPTIMISATION_EVALUATION.value:
            config = self.get_optimisation_evaluation_config(column)
        else:
            return self._gm.bad_request("Invalid source")
        return self._gm.success_response(config)

    def get_optimisation_evaluation_config(self, column):
        evaluation_id = column.source_id.split("-sourceid-")[1]
        optimisation_id = column.source_id.split("-sourceid-")[0]
        optimisation = get_object_or_404(
            OptimizationDataset,
            id=optimisation_id,
            dataset=column.dataset,
            deleted=False,
        )
        evaluation = get_object_or_404(
            UserEvalMetric, id=evaluation_id, dataset=column.dataset, deleted=False
        )
        return {
            "name": column.name,
            "template": evaluation.template.id,
            "template_config": evaluation.template.config,
            "description": evaluation.template.description,
            "config": run_settings(evaluation.config),
            "status": evaluation.status,
            "optimisation_name": optimisation.name,
            "optimisation_config": optimisation.model_config,
        }

    def get_experiment_config(self, column):
        experiment = get_object_or_404(
            ExperimentsTable, id=column.source_id, dataset=column.dataset, deleted=False
        )
        user_eval_template_ids = list(
            experiment.user_eval_template_ids.values("id", "name")
        )

        return {
            "name": column.name,
            "prompt_config": experiment.prompt_config,
            "status": experiment.status,
            "user_eval_template_ids": user_eval_template_ids,
        }

    def get_optimization_config(self, column):
        optimization = get_object_or_404(
            OptimizationDataset,
            id=column.source_id,
            dataset=column.dataset,
            deleted=False,
        )
        user_eval_template_ids = list(
            optimization.user_eval_template_ids.values("id", "name")
        )
        return {
            "name": column.name,
            "optimize_type": optimization.optimize_type,
            "optimized_k_prompts": optimization.optimized_k_prompts,
            "messages": optimization.messages,
            "status": optimization.status,
            "model_config": optimization.model_config,
            "user_eval_template_ids": user_eval_template_ids,
        }

    def get_run_prompt_config(self, column):
        run_prompt = get_object_or_404(
            RunPrompter, id=column.source_id, dataset=column.dataset, deleted=False
        )
        tool_names = list(run_prompt.tools.values_list("name", flat=True))
        return {
            "name": column.name,
            "model": run_prompt.model,
            "messages": run_prompt.messages,
            "output_format": run_prompt.output_format,
            "temperature": run_prompt.temperature,
            "frequency_penalty": run_prompt.frequency_penalty,
            "presence_penalty": run_prompt.presence_penalty,
            "max_tokens": run_prompt.max_tokens,
            "top_p": run_prompt.top_p,
            "response_format": run_prompt.response_format,
            "tool_choice": run_prompt.tool_choice,
            "tools": tool_names,
        }

    def get_evaluation_config(self, column):
        evaluation = get_object_or_404(
            UserEvalMetric, id=column.source_id, dataset=column.dataset, deleted=False
        )
        return {
            "name": column.name,
            "template": evaluation.template.id,
            "template_config": evaluation.template.config,
            "description": evaluation.template.description,
            "config": run_settings(evaluation.config),
            "status": evaluation.status,
        }

    def get_experiment_evaluation_config(self, column):
        # "<table>-<output>-sourceid-<metric>", or "<table>-sourceid-<metric>"
        # for earlier tables: the table id is the leading UUID.
        source_id = column.source_id or ""
        table_part, _, evaluation_id = source_id.partition("-sourceid-")
        if len(table_part) != 36 and table_part[36:37] != "-":
            raise Http404
        try:
            experiment_id = uuid.UUID(table_part[:36])
            evaluation_id = uuid.UUID(evaluation_id)
        except ValueError:
            raise Http404 from None
        # Keep request scope and unambiguous ownership while accepting both
        # source-dataset and snapshot columns, including output-qualified ids.
        dataset_id = column.dataset_id
        experiment_dataset = get_object_or_404(
            _request_experiment_dataset_queryset(self.request)
            .filter(
                Q(experiment__snapshot_dataset_id=dataset_id)
                | Q(experiment__dataset_id=dataset_id)
                | Q(experiments_datasets_created__snapshot_dataset_id=dataset_id)
                | Q(experiments_datasets_created__dataset_id=dataset_id)
            )
            .distinct(),
            id=experiment_id,
        )
        try:
            parent = _scoped_experiment_for_dataset(self.request, experiment_dataset)
        except ExperimentDatasetIntegrityError:
            raise Http404("Experiment not found") from None
        if dataset_id not in (parent.dataset_id, parent.snapshot_dataset_id):
            raise Http404("Experiment not found")
        evaluation = get_object_or_404(
            UserEvalMetric.objects.filter(
                organization_id=column.dataset.organization_id,
                dataset_id=dataset_id,
                deleted=False,
            ),
            id=evaluation_id,
        )
        return {
            "name": column.name,
            "template": evaluation.template.id,
            "template_config": evaluation.template.config,
            "description": evaluation.template.description,
            "config": run_settings(evaluation.config),
            "status": evaluation.status,
            "experiment_dataset": experiment_dataset.name,
            # The table's stored prompt config (db column "prompt_config");
            # ``prompt_config`` on the model is the ExperimentPromptConfig row.
            "experiment_dataset_config": experiment_dataset.legacy_prompt_config,
        }


class GetDatasetsView(APIView):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    @uses_db(DATABASE_FOR_DATASET_LIST, feature_key="feature:dataset_list")
    @validated_request(
        query_serializer=DatasetListQuerySerializer,
        responses={200: DatasetListResponseSerializer, **MODEL_HUB_ERROR_RESPONSES},
        reject_unknown_fields=True,
    )
    def get(self, request, *args, **kwargs):  # Changed from 'post' to 'get'
        from model_hub.models.dataset_stars import DatasetStar
        from tfc.utils.default_on import on_unless_turned_off

        columns_enabled = on_unless_turned_off("DATASET_LIST_COLUMNS_ENABLED")
        try:
            # Get pagination and sorting parameters
            page_size = request.GET.get(
                "page_size", 10
            )  # Changed from request.data.get
            current_page = request.GET.get("page", 0)  # Changed from request.data.get
            search_text = request.GET.get(
                "search_text", ""
            )  # Changed from request.data.get
            sort_params = request.GET.get("sort", [])  # Changed from request.data.get

            # Convert string parameters to appropriate types
            try:
                page_size = int(page_size)
                current_page = int(current_page)
            except (ValueError, TypeError):
                page_size = 10
                current_page = 0

            # Clamp page_size to valid range (aligned with UI/MCP: 1-100)
            from model_hub.constants import MAX_PAGE_SIZE

            page_size = max(1, min(page_size, MAX_PAGE_SIZE))

            # Parse sort_params if it's a string
            if isinstance(sort_params, str):
                try:
                    sort_params = json.loads(sort_params)
                except (ValueError, TypeError):
                    sort_params = []

            # Base queryset with annotations for counts.
            # Routes to replica when "feature:dataset_list" is opted in;
            # otherwise stays on default. The aggregate Subqueries
            # (number_of_datapoints/experiments/optimisations/derived)
            # inherit the alias because they're compiled into the same
            # SELECT, not separate related-manager calls.
            organization = _request_organization(request)
            base_dataset_qs = (
                Dataset.objects.db_manager(DATABASE_FOR_DATASET_LIST).none()
                if organization is None
                else _request_dataset_queryset(request)
                .using(DATABASE_FOR_DATASET_LIST)
                .filter(
                    _request_workspace_filter(request),
                    organization=organization,
                    deleted=False,
                    source__in=[
                        DatasetSourceChoices.DEMO.value,
                        DatasetSourceChoices.BUILD.value,
                        DatasetSourceChoices.OBSERVE.value,
                    ],
                )
            )
            queryset = base_dataset_qs.exclude(
                # Exclude datasets that are linked to scenarios
                scenarios__isnull=False
            ).annotate(
                number_of_datapoints=Coalesce(
                    Subquery(
                        Row.objects.filter(dataset=OuterRef("pk"), deleted=False)
                        .values("dataset")
                        .annotate(count=Count("id"))
                        .values("count")[:1]
                    ),
                    Value(0),
                ),
                number_of_experiments=Coalesce(
                    Subquery(
                        without_quick_tests(
                            ExperimentsTable.objects.filter(
                                dataset=OuterRef("pk"), deleted=False
                            )
                        )
                        .values("dataset")
                        .annotate(count=Count("id"))
                        .values("count")[:1]
                    ),
                    Value(0),
                ),
                number_of_optimisations=Coalesce(
                    Subquery(
                        OptimizeDataset.objects.filter(
                            column__dataset=OuterRef("pk"), deleted=False
                        )
                        .values("column__dataset")
                        .annotate(count=Count("id"))
                        .values("count")[:1]
                    ),
                    Value(0),
                ),
                derived_datasets_count=Coalesce(
                    Subquery(
                        # A quick test's variant is not a derived dataset.
                        without_quick_tests(
                            ExperimentDatasetTable.objects.filter(
                                experiment__dataset=OuterRef("pk"),
                                experiment__deleted=False,
                                deleted=False,
                            ),
                            prefix="experiment__",
                        )
                        .values("experiment__dataset")
                        .annotate(count=Count("id", distinct=True))
                        .values("count")[:1]
                    ),
                    Value(0),
                ),
            )
            queryset = queryset.annotate(
                starred=Exists(
                    DatasetStar.objects.filter(
                        dataset_id=OuterRef("pk"), user=request.user
                    )
                )
            )
            from model_hub.services.dataset_folders import filter_dataset_folders

            queryset = filter_dataset_folders(queryset, request.validated_query_data)
            if request.validated_query_data.get("starred", False):
                queryset = queryset.filter(starred=True)
            # Apply search filter if search_text is provided
            if search_text:
                queryset = queryset.filter(name__icontains=search_text)
            # Apply sorting
            column_mapping = {
                "name": "name",
                "number_of_datapoints": "number_of_datapoints",
                "number_of_experiments": "number_of_experiments",
                "number_of_optimisations": "number_of_optimisations",
                "derived_datasets": "derived_datasets_count",
                "derived_datasets_count": "derived_datasets_count",
                "created_at": "created_at",
            }
            if columns_enabled:
                column_mapping["updated_at"] = "updated_at"
            for sort_param in sort_params:
                column = sort_param.get("column_id")
                order = sort_param.get("type", "ascending")
                if column in column_mapping:
                    sort_field = column_mapping[column]
                    if order == "descending":
                        sort_field = f"-{sort_field}"
                    queryset = queryset.order_by(sort_field)
            # Personal stars lead; preserve the requested order within each group.
            queryset = queryset.order_by(
                "-starred", *(queryset.query.order_by or ("-created_at",)), "pk"
            )
            # Get total count before pagination
            total_datasets = queryset.count()
            total_pages = (total_datasets + page_size - 1) // page_size
            # Apply pagination at database level
            start = current_page * page_size
            if columns_enabled:
                queryset = queryset.select_related("user")
            queryset = list(queryset[start : start + page_size])
            from model_hub.services.dataset_agents import attachment_readback

            attachments = attachment_readback(request, queryset)
            # Prepare response data
            datasets = []
            for dataset in queryset:
                datasets.append(
                    {
                        "id": str(dataset.id),
                        "name": dataset.name,
                        "description": dataset.description,
                        "tags": dataset.tags,
                        "metadata": dataset.metadata,
                        "kind": (dataset.metadata or {}).get("kind") or "rows",
                        "starred": dataset.starred,
                        **attachments[dataset.id],
                        "folder": dataset.folder.path if dataset.folder_id else "",
                        "folder_id": str(dataset.folder_id)
                        if dataset.folder_id
                        else None,
                        "number_of_datapoints": dataset.number_of_datapoints,
                        "number_of_experiments": dataset.number_of_experiments,
                        "number_of_optimisations": dataset.number_of_optimisations,
                        "derived_datasets": dataset.derived_datasets_count,
                        "created_at": dataset.created_at.strftime("%Y-%m-%d %H:%M"),
                        "dataset_type": dataset.model_type,
                        "source": dataset.source,
                        "updated_at": dataset.updated_at,
                    }
                )
                if columns_enabled:
                    datasets[-1].update(
                        {
                            "created_by": str(dataset.user_id)
                            if dataset.user_id
                            else None,
                            "created_by_name": dataset.user.name
                            if dataset.user_id
                            else None,
                            "source": dataset.source,
                            "updated_at": dataset.updated_at.isoformat(),
                        }
                    )

            return self._gm.success_response(
                {
                    "datasets": datasets,
                    "total_pages": total_pages,
                    "total_count": total_datasets,
                }
            )
        except Exception as e:
            logger.exception(f"Error in fetching datasets: {str(e)}")
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_GET_DATASETS")
            )


def calculate_column_avg_score(column_id):
    avg_score = None
    column = get_object_or_404(Column, id=column_id)
    if column.source == SourceChoices.EVALUATION.value:
        # Get all cells for this column
        cells = Cell.objects.filter(column=column, deleted=False)
        if cells.exists():
            values = []
            for cell in cells:
                try:
                    if cell.value is not None:
                        if cell.value.lower() in ["pass", "fail", "passed", "failed"]:
                            values.append(
                                cell.value.lower() == "pass"
                                or cell.value.lower() == "passed"
                            )
                        elif cell.value.isdigit():
                            values.append(float(cell.value))
                        else:
                            continue
                except (ValueError, TypeError):
                    continue

            if values:
                avg_score = sum(values) / len(values)
        else:
            logger.info("no values found")
    return avg_score


# Column statuses an evaluation run ends with when some or all of its cells
# errored.
ERRORED_EVAL_COLUMN_STATUSES = (
    StatusType.FAILED.value,
    StatusType.PARTIAL_COMPLETED.value,
)


def grid_eval_column_status(metric_status, column_status):
    """The status the dataset grid shows for an evaluation column.

    An evaluation records each row's error in its cell and finishes with the
    metric COMPLETED, while the column ends FAILED when every cell errored and
    PARTIAL_COMPLETED when some did. Once the metric has completed, the column
    status says how the run went. Any other metric status (running, queued,
    failed) is shown as it is.
    """
    if (
        metric_status == StatusType.COMPLETED.value
        and column_status in ERRORED_EVAL_COLUMN_STATUSES
    ):
        return column_status
    return metric_status


class GetDatasetTableView(APIView):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]
    # parser_classes = (MultiPartParser, FormParser, JSONParser)

    def _apply_filters(
        self,
        all_cells,
        rows,
        filters,
        error_messages,
        columns_map,
        *,
        dataset=None,
        user_id=None,
        deadline=None,
        strict=False,
    ):
        from model_hub.services.dataset_collab_translate import (
            filter_other_language_rows,
        )
        from model_hub.services.dataset_splits import filter_split_rows

        validate_read_columns(filters, [], columns_map)
        if deadline is None and any(
            item["column_id"] in {"system:language", "system:expression"}
            for item in filters
        ):
            deadline = BoundedDatasetReadDeadline.start()
        if any(item["column_id"] == "system:language" for item in filters):
            if dataset is None:
                raise serializers.ValidationError("An authorized dataset is required.")
            rows = filter_other_language_rows(
                dataset,
                rows,
                deadline=deadline,
            )
        # Apply filters if any
        for filter_item in filters:
            if filter_item["column_id"] == "system:language":
                continue
            if filter_item["column_id"] == "system:row_ids":
                # Intersect authorized rows, never look up supplied IDs globally.
                rows = rows.filter(
                    id__in=validate_row_ids_filter(filter_item["filter_config"])
                )
                continue
            if filter_item.get("column_id") in COLLAB_FILTERS:
                # A failed collaboration read must never return unfiltered rows.
                rows = apply_collab_filter(rows, filter_item, dataset, user_id)
                continue
            if filter_item.get("column_id") == "system:expression":
                rows = filter_expression_rows(
                    all_cells,
                    rows,
                    filter_item.get("filter_config") or {},
                    columns_map,
                    deadline=deadline,
                )
                continue
            nested_path = nested_filter_path(filter_item, columns_map)
            if nested_path is not None:
                # Never swallow a nested read failure and return unfiltered rows.
                rows = apply_nested_filter(all_cells, rows, filter_item, nested_path)
                continue
            try:
                column_id = filter_item.get("column_id")
                filter_config = filter_item.get("filter_config") or {}

                if not column_id or not filter_config:
                    continue

                filter_type = filter_config.get("filter_type")
                filter_op = filter_config.get("filter_op")
                filter_value = filter_config.get("filter_value")
                if column_id == "system:splits":
                    rows = filter_split_rows(rows, filter_config)
                    continue
                if column_id in FAILED_FILTERS:
                    rows = apply_failed_filter(
                        all_cells, rows, filter_item, columns_map
                    )
                    continue
                cells = all_cells.filter(column_id=column_id)

                if filter_op in ("is_null", "is_not_null"):
                    non_empty_row_ids = cells.exclude(
                        Q(value__isnull=True) | Q(value="")
                    ).values_list("row_id", flat=True)
                    if filter_op == "is_null":
                        rows = rows.exclude(id__in=non_empty_row_ids)
                        continue
                    rows = rows.filter(id__in=non_empty_row_ids, deleted=False)
                    continue

                if filter_type == "number":
                    operator_map = {
                        "greater_than": "gt",
                        "less_than": "lt",
                        "equals": "exact",
                        "not_equals": "exact",
                        "greater_than_or_equal": "gte",
                        "less_than_or_equal": "lte",
                    }

                    if filter_op in ["between", "not_between"]:
                        # Expect filter_value to be a list/array of [min, max]
                        if not isinstance(filter_value, list) or len(filter_value) != 2:
                            message = "Between operations \
                                    require an array of [min, max] values"
                            error_messages.append(message)
                            raise ValueError(message)

                        min_val, max_val = (
                            float(filter_value[0]),
                            float(filter_value[1]),
                        )

                        column_type = columns_map.get(column_id).data_type
                        if column_type == DataTypeChoices.AUDIO.value:
                            cells = cells.filter(
                                value__regex=r"^https?:\/\/[^\s]+$", deleted=False
                            ).annotate(
                                numeric_value=Cast(
                                    F("column_metadata__audio_duration_seconds"),
                                    output_field=FloatField(),
                                )
                            )
                            # cells = cells.filter(id__in=filtered_cell_ids, deleted=False)
                        else:
                            # Regular number filtering on value field
                            cells = cells.filter(
                                value__regex=r"^-?\d*\.?\d+$", deleted=False
                            ).annotate(numeric_value=Cast("value", FloatField()))

                        between_filter = Q(numeric_value__gte=min_val) & Q(
                            numeric_value__lte=max_val
                        )
                        if filter_op == "not_between":
                            cells = cells.filter(~between_filter, deleted=False)
                        else:
                            cells = cells.filter(between_filter, deleted=False)

                    elif filter_op in operator_map:
                        filter_value = float(filter_value)

                        column_type = columns_map.get(column_id).data_type
                        filter_kwargs = {
                            f"numeric_value__{operator_map[filter_op]}": filter_value
                        }
                        if column_type == DataTypeChoices.AUDIO.value:
                            # Fetching audio duration from column_metadata for filtering
                            cells = cells.filter(
                                value__regex=r"^https?:\/\/[^\s]+$"
                            ).annotate(
                                numeric_value=Cast(
                                    "column_metadata__audio_duration_seconds",
                                    output_field=FloatField(),
                                )
                            )
                        else:
                            # Regular number filtering on value field
                            cells = cells.filter(
                                value__regex=r"^-?\d*\.?\d+$", deleted=False
                            ).annotate(numeric_value=Cast("value", FloatField()))

                        if filter_op == "not_equals":
                            cells = cells.filter(~Q(**filter_kwargs), deleted=False)
                        else:
                            cells = cells.filter(**filter_kwargs, deleted=False)

                    else:
                        message = "Invalid filter operation. \
                        operations are: greater_than, less_than, equals, \
                        not_equals, greater_than_or_equal, less_than_or_equal, \
                        between, not_between"
                        error_messages.append(message)
                        raise ValueError(message)

                elif filter_type in (
                    "text",
                    "array",
                    "categorical",
                    "thumbs",
                    "annotator",
                ):
                    if filter_op in ("in", "not_in"):
                        if not isinstance(filter_value, list):
                            message = "in/not_in operations require a list value"
                            error_messages.append(message)
                            raise ValueError(message)
                        value_condition = Q()
                        for item in filter_value:
                            value_condition |= Q(value__iexact=str(item))
                        if filter_op == "not_in":
                            cells = cells.filter(~value_condition, deleted=False)
                        else:
                            cells = cells.filter(value_condition, deleted=False)
                        rows = rows.filter(
                            id__in=cells.values_list("row_id", flat=True),
                            deleted=False,
                        )
                        continue

                    condition = or_text_filter_q("value", filter_op, filter_value)
                    if condition is None:
                        message = (
                            "Invalid filter operation. Allowed operations are: "
                            + ", ".join(TEXT_FILTER_LOOKUPS)
                        )
                        error_messages.append(message)
                        raise ValueError(message)
                    cells = cells.filter(condition, deleted=False)

                elif filter_type == "boolean":
                    filter_value = str(filter_value).lower()
                    if filter_value not in ["true", "false"]:
                        raise ValueError(
                            "Invalid filter value. Allowed values are: true, false"
                        )
                    truthy = Q(value__icontains="true") | Q(value__iexact="Passed")
                    falsy = Q(value__icontains="false") | Q(value__iexact="Failed")
                    if filter_value == "true":
                        match_condition = truthy
                    else:
                        match_condition = falsy

                    if filter_op == "equals":
                        cells = cells.filter(match_condition, deleted=False)
                    elif filter_op == "not_equals":
                        cells = cells.filter(~match_condition, deleted=False)
                    else:
                        raise ValueError(
                            "Invalid filter operation. Allowed operations are: equals, not_equals, is_null, is_not_null"
                        )

                elif filter_type == "datetime":
                    valid_dates = []

                    if isinstance(filter_value, str):
                        try:
                            valid_dates = [
                                datetime.strptime(filter_value, "%Y-%m-%d %H:%M:%S")
                            ]
                        except Exception:
                            pass  # Silently skip invalid format

                    elif isinstance(filter_value, list):
                        for date_str in filter_value:
                            if date_str:
                                try:
                                    valid_dates.append(
                                        datetime.strptime(date_str, "%Y-%m-%d %H:%M:%S")
                                    )
                                except Exception:
                                    continue  # Silently skip invalid format or type

                    # No valid datetime to filter on
                    if not valid_dates and filter_op in [
                        "equals",
                        "not_equals",
                        "greater_than",
                        "less_than",
                        "greater_than_or_equal",
                        "less_than_or_equal",
                    ]:
                        return rows  # skip filtering

                    # Determine filter kwargs
                    if filter_op in ["between", "not_between"]:
                        start = valid_dates[0] if len(valid_dates) > 0 else None
                        end = valid_dates[1] if len(valid_dates) > 1 else None

                        if start is None and end is None:
                            return rows  # nothing to filter

                        elif start is None:
                            filter_kwargs = {"value__lte": end}
                        elif end is None:
                            filter_kwargs = {"value__gte": start}
                        else:
                            filter_kwargs = {"value__range": (start, end)}

                        if filter_op == "not_between":
                            cells = cells.filter(~Q(**filter_kwargs), deleted=False)
                        else:
                            cells = cells.filter(**filter_kwargs, deleted=False)

                    else:
                        datetime_ops = {
                            "equals": {"value": valid_dates[0]},
                            "not_equals": {"value": valid_dates[0], "negate": True},
                            "greater_than": {"value__gt": valid_dates[0]},
                            "less_than": {"value__lt": valid_dates[0]},
                            "greater_than_or_equal": {"value__gte": valid_dates[0]},
                            "less_than_or_equal": {"value__lte": valid_dates[0]},
                        }

                        if filter_op in datetime_ops:
                            filter_kwargs = datetime_ops[filter_op]
                            if filter_kwargs.pop("negate", False):
                                cells = cells.filter(~Q(**filter_kwargs), deleted=False)
                            else:
                                cells = cells.filter(**filter_kwargs, deleted=False)

                # Filter the rows based on matching cell row IDs
                rows = rows.filter(
                    id__in=cells.values_list("row_id", flat=True), deleted=False
                )
                # return

            except Exception as e:
                if strict:
                    # A destructive caller must never receive an unfiltered fallback.
                    raise
                logger.exception(f"error in filter : {e}")
        return rows

    def _apply_sorting(
        self, all_cells, rows, sort_configs, error_messages, columns_map
    ):
        """Apply one database-native cell sort without materializing all row IDs.

        The legacy implementation built a Python list for every matching Cell
        and then emitted one CASE/WHEN plus one IN parameter per row before the
        outer queryset was paginated. A correlated scalar subquery keeps the
        work in PostgreSQL and lets the caller apply its normal bounded slice.
        """

        for sort_item in sort_configs:
            try:
                column_id = sort_item.get("column_id")
                sort_type = sort_item.get("type")

                if not column_id or not sort_type:
                    continue

                if column_id == "system:order":
                    rows = rows.annotate(_dataset_sort_value=F("order")).order_by(
                        "-order" if sort_type == "descending" else "order", "id"
                    )
                    continue

                column = columns_map.get(column_id)
                if column is None:
                    continue
                cells = all_cells.filter(
                    column_id=column_id,
                    row_id=OuterRef("pk"),
                    deleted=False,
                ).order_by("id")
                column_type = column.data_type

                if (
                    column_type == DataTypeChoices.TEXT.value
                    or column_type == DataTypeChoices.BOOLEAN.value
                ):
                    value_subquery = cells.values("value")[:1]

                elif (
                    column_type == DataTypeChoices.INTEGER.value
                    or column_type == DataTypeChoices.FLOAT.value
                ):
                    cells = cells.filter(
                        value__regex=r"^-?\d*\.?\d+$",
                    ).annotate(numeric_value=Cast("value", FloatField()))
                    value_subquery = cells.values("numeric_value")[:1]

                elif column_type == DataTypeChoices.DATETIME.value:
                    cells = cells.annotate(
                        datetime_value=Cast("value", DateTimeField()),
                    )
                    value_subquery = cells.values("datetime_value")[:1]

                elif column_type == DataTypeChoices.AUDIO.value:
                    cells = cells.annotate(
                        numeric_value=Cast(
                            "column_metadata__audio_duration_seconds",
                            output_field=FloatField(),
                        ),
                    )
                    value_subquery = cells.values("numeric_value")[:1]

                else:
                    continue

                cell_id_subquery = cells.values("id")[:1]
                rows = rows.annotate(
                    _dataset_sort_cell_id=Subquery(cell_id_subquery),
                    _dataset_sort_value=Subquery(value_subquery),
                ).filter(_dataset_sort_cell_id__isnull=False, deleted=False)
                value_order = F("_dataset_sort_value")
                if sort_type == "descending":
                    value_order = value_order.desc(nulls_last=True)
                else:
                    value_order = value_order.asc(nulls_last=True)
                rows = rows.order_by(value_order, "id")

            except Exception as e:
                logger.error(f"error in sort : {e}")
        return rows

    def _apply_search(self, cells, rows, search, dataset_id, error_messages):
        search_key = search.get("key", "")
        search_value = search.get("type", ["text", "image", "audio"])

        if not search_key:
            return rows, {}

        if isinstance(search_key, str):
            search_key = search_key.lower()

        matched_cell_ids = set()
        search_results = {}

        # Text search
        if "text" in search_value:
            results = SQLQueryHandler.search_cells_by_text(search_key, dataset_id)

            for result in results:
                cell_id, key_exists, indices = result
                matched_cell_ids.add(cell_id)
                search_results[str(cell_id)] = {
                    "key_exists": key_exists,
                    "indices": indices,
                }

        # Image and audio search
        # for search_type in ["image", "audio"]:
        #     embedding_manager = EmbeddingManager()
        #     if search_type in search_value:
        #         if search_type == "image":
        #             has_image = Column.objects.filter(dataset_id=dataset_id, data_type=DataTypeChoices.IMAGE.value).exists()
        #             if not has_image:
        #                 logger.info(f"No image columns found for dataset_id: {dataset_id}")
        #                 continue
        #         elif search_type == "audio":
        #             has_audio = Column.objects.filter(dataset_id=dataset_id, data_type=DataTypeChoices.AUDIO.value).exists()
        #             if not has_audio:
        #                 logger.info(f"No audio columns found for dataset_id: {dataset_id}")
        #                 continue

        #         res = embedding_manager.retrieve_rag_cells(
        #             query=search_key,
        #             dataset_id=dataset_id,
        #             input_type="text",
        #             filter_by={"input_type": search_type},
        #         )

        #         if res is None:
        #             error_messages.append(
        #                 f"Failed to retrieve {search_type} embeddings for '{search_key}'"
        #             )
        #             continue

        #         matched_cell_ids.update(
        #             {
        #                 row["metadata"].get("cell_id")
        #                 for row in res
        #                 if row["metadata"].get("cell_id")
        #             }
        #         )

        #         for row in res:
        #             cell_id = row["metadata"].get("cell_id")
        #             if cell_id:
        #                 search_results[str(cell_id)] = {
        #                     "key_exists": True,
        #                     "indices": None,  # Not applicable for non-text
        #                 }

        # Find rows that contain the matched cells
        matched_cells = cells.filter(
            id__in=matched_cell_ids, deleted=False, dataset=dataset_id
        ).values("row_id")
        matched_row_ids = set(matched_cells.values_list("row_id", flat=True))
        filtered_rows = rows.filter(id__in=matched_row_ids, dataset=dataset_id)

        return filtered_rows, search_results

    @validated_request(
        query_serializer=DatasetTableQuerySerializer,
        responses={
            200: DatasetTableResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
            413: ModelHubErrorResponseSerializer,
            503: ModelHubErrorResponseSerializer,
        },
    )
    def get(self, request, dataset_id, *args, **kwargs):
        from model_hub.services.dataset_splits import validate_request_split_filters

        validate_request_split_filters(request, dataset_id)
        query_data = request.validated_query_data
        exact_snapshot = query_data.get("exact_snapshot", False) or bool(
            query_data.get("cursor")
        )
        if exact_snapshot:
            # REPEATABLE READ is required only for the signed continuation
            # flow. Keep legacy grid reads out of a transaction so this new
            # endpoint capability does not extend their MVCC lifetime.
            with transaction.atomic():
                return self._get_dataset_table(request, dataset_id, *args, **kwargs)
        return self._get_dataset_table(request, dataset_id, *args, **kwargs)

    def _get_dataset_table(self, request, dataset_id, *args, **kwargs):
        exact_snapshot = False
        exact_deadline = None
        language_deadline = BoundedDatasetReadDeadline.start()

        def exact_checkpoint(*, before_statement=False):
            if exact_deadline is None:
                return
            if before_statement:
                exact_deadline.set_statement_timeout()
            else:
                exact_deadline.checkpoint()

        try:
            query_data = request.validated_query_data

            filters = query_data.get("filters", [])
            sort_configs = query_data.get("sort", [])
            search = query_data.get("search", {})
            # The serializer preserves legacy clamping and rejects oversized
            # pages only for the signed exact-import flow.
            page_size = query_data.get("page_size", 10)
            current_page = query_data.get("current_page_index", 0)
            column_config_only = query_data.get("column_config_only", False)
            cursor_token = query_data.get("cursor")
            exact_snapshot = query_data.get("exact_snapshot", False) or bool(
                cursor_token
            )
            if exact_snapshot:
                # Every exact page shares this one absolute wall.  Later SQL
                # statements receive only the time remaining on this action;
                # Python stages checkpoint the same monotonic deadline.
                exact_deadline = DatasetTableReadDeadline.start()
            if exact_snapshot and (
                filters
                or sort_configs
                or search
                or column_config_only
                or (not cursor_token and current_page != 0)
            ):
                return self._gm.bad_request(
                    "Exact dataset continuation starts at page 0 and does not "
                    "accept filters, search, sorting, or column-only mode."
                )

            snapshot_revision = None
            snapshot_cursor = None
            snapshot_bound = False
            current_snapshot = None
            if exact_snapshot:
                try:
                    current_snapshot = begin_repeatable_read_snapshot(exact_deadline)
                except DatasetTableSnapshotUnavailable as exc:
                    return Response(
                        {
                            "status": False,
                            "code": "dataset_snapshot_unavailable",
                            "message": str(exc),
                        },
                        status=status.HTTP_503_SERVICE_UNAVAILABLE,
                    )
            # Get base dataset and rows
            organization = _request_organization(request)
            if organization is None:
                return self._gm.not_found(get_error_message("DATASET_NOT_FOUND"))
            try:
                exact_checkpoint(before_statement=True)
                dataset_query = _request_dataset_queryset(request).select_related(
                    "organization"
                )
                if exact_snapshot:
                    # Verify these potentially large fields in PostgreSQL before
                    # asking Django to decode/materialize them.
                    dataset_query = dataset_query.select_related(None).defer(
                        "column_order",
                        "column_config",
                        "dataset_config",
                        "synthetic_dataset_config",
                        # This field is not part of the exact GT response and
                        # can contain an unbounded generated summary.
                        "eval_reasons",
                    )
                dataset = dataset_query.filter(
                    _request_workspace_filter(request),
                    organization=organization,
                    deleted=False,
                ).get(id=dataset_id)
            except Dataset.DoesNotExist:
                return self._gm.not_found(get_error_message("DATASET_NOT_FOUND"))

            if not exact_snapshot:
                processing_response = dataset_import_grid_response(
                    dataset,
                    page_size=page_size,
                    page_index=current_page,
                    columns_only=column_config_only,
                    config_view=lambda config: scoped_dataset_config(
                        request, dataset, config
                    ),
                )
                if processing_response is not None:
                    return processing_response

            if exact_snapshot:
                try:
                    exact_checkpoint()
                    if cursor_token:
                        snapshot_cursor = decode_dataset_table_cursor(
                            cursor_token,
                            dataset_id=str(dataset.id),
                            organization_id=str(dataset.organization_id),
                            workspace_id=(
                                str(dataset.workspace_id)
                                if dataset.workspace_id
                                else None
                            ),
                            page_index=current_page,
                            page_size=page_size,
                        )
                        snapshot_revision = snapshot_cursor.revision
                        assert_dataset_table_revision(
                            dataset_id=str(dataset.id),
                            revision=snapshot_revision,
                            deadline=exact_deadline,
                        )
                    else:
                        snapshot_revision = capture_dataset_table_revision(
                            dataset_id=str(dataset.id),
                            snapshot=current_snapshot,
                            deadline=exact_deadline,
                        )
                    assert_dataset_table_shape_within_limits(
                        dataset_id=str(dataset.id),
                        deadline=exact_deadline,
                    )
                    exact_checkpoint(before_statement=True)
                    dataset.refresh_from_db(
                        fields=[
                            "column_order",
                            "column_config",
                            "dataset_config",
                            "synthetic_dataset_config",
                        ]
                    )
                    snapshot_bound = True
                except DatasetTableSnapshotChanged as exc:
                    return Response(
                        {
                            "status": False,
                            "code": exc.code,
                            "message": str(exc),
                        },
                        status=status.HTTP_409_CONFLICT,
                    )
                except DatasetTableCursorError as exc:
                    return Response(
                        {
                            "status": False,
                            "code": exc.code,
                            "message": str(exc),
                        },
                        status=status.HTTP_400_BAD_REQUEST,
                    )
                except DatasetTableSnapshotUnavailable as exc:
                    return Response(
                        {
                            "status": False,
                            "code": "dataset_snapshot_unavailable",
                            "message": str(exc),
                        },
                        status=status.HTTP_503_SERVICE_UNAVAILABLE,
                    )
            # ``order`` is not unique.  The UUID tie-breaker makes adjacent
            # bounded pages deterministic instead of allowing equal-order rows
            # to move between page requests.
            rows = Row.objects.filter(dataset=dataset, deleted=False).order_by(
                "order", "id"
            )
            if snapshot_bound:
                # Row.metadata is not returned by this endpoint and is not
                # needed for the keyset. Avoid decoding arbitrary JSON before
                # the exact page's cell/response fences run.
                rows = rows.only("id", "dataset_id", "order")
            # JSONField historically accepted NULL and non-object values.
            # Presentation config is optional and must not make an otherwise
            # exact Dataset/Column/Row/Cell snapshot unreadable.
            existing_column_config = (
                dataset.column_config if isinstance(dataset.column_config, dict) else {}
            )
            error_messages = []
            # print("exiting sort")
            # Calculate legacy pagination offsets. Exact reads replace this
            # with the signed keyset below.
            start = current_page * page_size
            end = start + page_size

            # Get column configuration - fetch all non-deleted columns for
            # the dataset; use column_order only for sorting.
            column_order = dataset.column_order or []
            column_order_set = set(column_order)
            qs = readable_columns(dataset)
            if snapshot_bound:
                # BaseModel's -created_at ordering is not total when bulk
                # inserts share a timestamp. The signed continuation requires
                # an identical ordered column inventory on every page.
                qs = qs.order_by("-created_at", "id")
            exact_checkpoint(before_statement=True)
            all_columns = list(qs)
            columns_map = {str(col.id): col for col in all_columns}

            # Names of EVALUATION_REASON columns in this dataset. Reason columns
            # are always created as "{eval_column.name}-reason" (see
            # AddUserEvalView / EditAndRunUserEvalView / eval_group flows), so
            # pairing by name avoids coupling to the source_id format.
            reason_column_names = {
                _c.name
                for _c in all_columns
                if _c.source == SourceChoices.EVALUATION_REASON.value
            }

            # Sort: columns in column_order come first (in that order),
            # then any columns missing from column_order appended at the end.
            ordered_columns = []
            for col_id in column_order:
                if col_id in columns_map:
                    ordered_columns.append(columns_map[col_id])
            for col in all_columns:
                if str(col.id) not in column_order_set:
                    ordered_columns.append(col)
            columns = ordered_columns
            column_config = []

            cells = Cell.objects.filter(
                dataset=dataset, row__in=rows, column__in=columns, deleted=False
            )
            try:
                validate_read_columns(filters, sort_configs, columns_map)
            except serializers.ValidationError as exc:
                return self._gm.bad_request(exc.detail)
            counts = (
                None
                if snapshot_bound or column_config_only
                else failure_counts(cells, columns_map)
            )

            if filters:
                rows = self._apply_filters(
                    cells,
                    rows,
                    filters,
                    error_messages,
                    columns_map,
                    dataset=dataset,
                    user_id=request.user.pk,
                    deadline=language_deadline,
                )
            search_results = {}
            if search:
                rows, search_results = self._apply_search(
                    cells, rows, search, dataset.id, error_messages
                )

            if sort_configs:
                rows = self._apply_sorting(
                    cells, rows, sort_configs, error_messages, columns_map
                )

            # Get total count using DB COUNT instead of loading all rows
            if snapshot_bound:
                exact_checkpoint()
                total_rows = snapshot_revision.active_rows
            else:
                total_rows = rows.count()

            def process_single_column(
                column,
                existing_column_config,
                idx,
                result_queue,
                uem_map,
                run_prompter_map,
                optimisation_map,
                experiment_map,
                columns_map,
                eval_cell_counts=None,
            ):
                try:
                    exact_checkpoint()
                    if column_config_only:
                        avg_score = calculate_column_average(column)
                        is_numeric_eval = avg_score.get("is_numeric_eval", False)
                        is_numeric_eval_percentage = avg_score.get(
                            "is_numeric_eval_percentage", False
                        )
                        avg_score = avg_score.get("average", None)
                    else:
                        avg_score = None
                        is_numeric_eval = False
                        is_numeric_eval_percentage = False

                    status = column.status
                    metadata = {"run_prompt": False, "run_prompt_id": []}
                    column_metadata = sanitize_operation_metadata(column)
                    # Historical columns can have NULL (and JSONField can
                    # technically contain a non-object). Presentation
                    # metadata is optional; it must not make an otherwise
                    # ledger-complete exact dataset page permanently fail.
                    if isinstance(column_metadata, dict):
                        metadata.update(column_metadata)
                    eval_tag = []
                    choices_map = {}
                    reason_column_flag = False

                    # Handle EVALUATION source
                    if column.source == SourceChoices.EVALUATION.value:
                        # Source of truth: does a paired EVALUATION_REASON
                        # column actually exist for this eval column? Pair by
                        # name convention ("{eval_name}-reason") — independent
                        # of source_id format.
                        reason_column_flag = (
                            f"{column.name}-reason" in reason_column_names
                        )
                        user_eval_metric = uem_map.get(column.source_id)
                        if user_eval_metric:
                            status = grid_eval_column_status(
                                user_eval_metric.status, column.status
                            )
                            cell_counts = (eval_cell_counts or {}).get(column.id)
                            if status in ERRORED_EVAL_COLUMN_STATUSES and cell_counts:
                                metadata["error_count"] = cell_counts["error"]
                                metadata["cell_count"] = cell_counts["total"]
                            eval_tag = user_eval_metric.template.eval_tags
                            tmpl_cfg = user_eval_metric.template.config or {}
                            choices_map = tmpl_cfg.get("choices_map", {})
                            # Fallbacks when no paired reason column exists yet:
                            # 1) Explicit template flag (legacy evals created
                            #    before physical reason columns were auto-
                            #    materialized, and composites which always
                            #    populate their aggregate reason cell via
                            #    CompositeEvaluationRunner).
                            # 2) AgentEvaluator / custom evals emit reason
                            #    inline into cell.value_infos rather than a
                            #    separate column.
                            if not reason_column_flag:
                                reason_column_flag = bool(
                                    tmpl_cfg.get("reason_column", False)
                                    or tmpl_cfg.get("eval_type_id")
                                    == AGENT_EVALUATOR_TYPE_ID
                                    or tmpl_cfg.get("custom_eval", False)
                                )
                            if column_config_only:
                                runner = EvaluationRunner(
                                    user_eval_metric_id=user_eval_metric.id,
                                    is_only_eval=True,
                                    format_output=True,
                                    source="dataset_evaluation",
                                    source_id=user_eval_metric.template.id,
                                )
                                cols_used = runner._get_all_column_ids_being_used(
                                    user_eval_metric=user_eval_metric
                                )
                                for eval_column_id in cols_used:
                                    eval_column = columns_map.get(eval_column_id)
                                    if (
                                        eval_column
                                        and eval_column.source
                                        == SourceChoices.RUN_PROMPT.value
                                    ):
                                        metadata["run_prompt"] = True
                                        metadata["run_prompt_id"].append(eval_column.id)

                    # Handle OPTIMISATION source
                    elif column.source == SourceChoices.OPTIMISATION.value:
                        if optimisation_map.get(column.source_id):
                            status = optimisation_map.get(column.source_id).status

                    # Handle OPTIMISATION_EVALUATION source
                    elif column.source == SourceChoices.OPTIMISATION_EVALUATION.value:
                        optimisation_id, separator, user_metric_id = str(
                            column.source_id or ""
                        ).partition("-sourceid-")
                        optimisation = (
                            optimisation_map.get(optimisation_id)
                            if optimisation_id
                            else None
                        )
                        # Exact snapshot reads intentionally do not hydrate
                        # OptimizationDataset: it is outside the dataset
                        # revision fingerprint and is not needed by Ground
                        # Truth import. Preserve the fingerprint-bound Column
                        # status when that presentation enrichment is absent
                        # instead of dropping the column and turning every
                        # retry into a dataset_exact_read_failed response.
                        if optimisation is not None:
                            status = optimisation.status
                        if column_config_only and separator and user_metric_id:
                            user_eval = uem_map.get(user_metric_id)
                            if user_eval:
                                choices_map = user_eval.template.config.get(
                                    "choices_map", {}
                                )
                                reason_column_flag = bool(
                                    user_eval.template.config.get(
                                        "reason_column", False
                                    )
                                )
                                runner = EvaluationRunner(
                                    user_eval_metric_id=user_metric_id,
                                    is_only_eval=True,
                                    format_output=True,
                                    source="optimization",
                                    source_id=user_eval.template.id,
                                )
                                cols_used = runner._get_all_column_ids_being_used(
                                    user_eval_metric=user_eval
                                )
                                for eval_column_id in cols_used:
                                    eval_column = columns_map.get(eval_column_id)
                                    if (
                                        eval_column
                                        and eval_column.source
                                        == SourceChoices.RUN_PROMPT.value
                                    ):
                                        metadata["run_prompt"] = (
                                            True  # to show in feedback to improve prompt
                                        )
                                        metadata["run_prompt_id"].append(eval_column.id)

                    # Handle RUN_PROMPT source
                    elif column.source == SourceChoices.RUN_PROMPT.value:
                        model_name = "gpt-4o-mini"  # Default model name if run_prompter not present
                        status = None
                        # The cells' organization, so a custom model's header
                        # cost uses its saved price as its cells do.
                        price_org_id = dataset.organization_id
                        run_prompter = run_prompter_map.get(column.source_id)
                        if run_prompter:
                            status = run_prompter.status
                            model_name = run_prompter.model
                            price_org_id = run_prompter.organization_id or price_org_id

                        if status == StatusType.COMPLETED.value:
                            if column_config_only:
                                # Use DB aggregation instead of per-cell Python loop
                                agg = (
                                    Cell.objects.filter(
                                        column=column,
                                        deleted=False,
                                    )
                                    .exclude(
                                        status=CellStatus.ERROR.value,
                                    )
                                    .aggregate(
                                        cell_count=Count("id"),
                                        total_prompt_tokens=Sum("prompt_tokens"),
                                        total_completion_tokens=Sum(
                                            "completion_tokens"
                                        ),
                                        total_response_time=Sum("response_time"),
                                    )
                                )
                                cell_count = agg["cell_count"] or 0
                                if cell_count:
                                    total_prompt = agg["total_prompt_tokens"] or 0
                                    total_completion = (
                                        agg["total_completion_tokens"] or 0
                                    )
                                    total_response = agg["total_response_time"] or 0
                                    total_tokens = total_prompt + total_completion

                                    # Single cost calculation on totals (pricing is linear)
                                    cost_calculation = calculate_total_cost(
                                        model_name,
                                        {
                                            "prompt_tokens": total_prompt,
                                            "completion_tokens": total_completion,
                                        },
                                        organization_id=price_org_id,
                                    )
                                    total_cost = (
                                        cost_calculation.get("total_cost", 0) or 0
                                    )

                                    metadata["average_latency"] = (
                                        total_response / cell_count
                                    )
                                    metadata["average_cost"] = total_cost / cell_count
                                    metadata["average_tokens"] = (
                                        total_tokens / cell_count
                                    )
                                else:
                                    metadata.update(
                                        {
                                            "average_latency": None,
                                            "average_cost": None,
                                            "average_tokens": None,
                                        }
                                    )

                    # Handle EXPERIMENT source
                    elif column.source == SourceChoices.EXPERIMENT.value:
                        if experiment_map.get(column.source_id):
                            status = experiment_map.get(column.source_id).status

                    raw_column_display_config = existing_column_config.get(
                        str(column.id), {}
                    )
                    column_display_config = (
                        raw_column_display_config
                        if isinstance(raw_column_display_config, dict)
                        else {}
                    )
                    safe_column_config = {
                        **existing_column_config,
                        str(column.id): {
                            **column_display_config,
                            "is_frozen": column_display_config.get("is_frozen", None),
                            "is_visible": column_display_config.get("is_visible", True),
                        },
                    }
                    result = format_table_column(
                        column,
                        safe_column_config,
                        idx,
                        status=status,
                        metadata=metadata,
                        eval_tag=eval_tag,
                        avg_score=avg_score,
                        choices_map=choices_map,
                        reason_column_flag=reason_column_flag,
                        is_numeric_eval=is_numeric_eval,
                        is_numeric_eval_percentage=is_numeric_eval_percentage,
                    )
                    exact_checkpoint()
                    result_queue.put((idx, result))
                except (DatasetTableReadDeadlineExceeded, DatabaseError):
                    if snapshot_bound:
                        raise
                    logger.exception(
                        "Error processing a legacy dataset column within its read."
                    )
                    result_queue.put((idx, None))
                except Exception as e:
                    logger.exception(f"Error processing column {column.id}: {str(e)}")
                    result_queue.put((idx, None))

            # Combine queries for both UEM and RunPrompter objects
            source_ids = {
                "uem": set(),
                "run_prompter": set(),
                "optimization": set(),
                "experiment": set(),
            }

            for column in columns:
                if column.source == SourceChoices.EVALUATION.value:
                    source_ids["uem"].add(column.source_id)
                elif column.source == SourceChoices.OPTIMISATION_EVALUATION.value:
                    optimisation_id, separator, user_metric_id = str(
                        column.source_id or ""
                    ).partition("-sourceid-")
                    if separator and optimisation_id and user_metric_id:
                        source_ids["optimization"].add(optimisation_id)
                        source_ids["uem"].add(user_metric_id)
                elif column.source == SourceChoices.RUN_PROMPT.value:
                    source_ids["run_prompter"].add(column.source_id)
                elif column.source == SourceChoices.OPTIMISATION.value:
                    source_ids["optimization"].add(column.source_id)
                elif column.source == SourceChoices.EXPERIMENT.value:
                    source_ids["experiment"].add(column.source_id)

            uem_map = {}
            run_prompter_map = {}
            optimisation_map = {}
            experiment_map = {}

            # Exact GT pages expose only fingerprint-bound
            # Dataset/Column/Row/Cell state. Source enrichments belong to other
            # tables and are not consumed by the importer, so reading them here
            # would widen the transaction and make repeated pages depend on
            # unfenced data.
            if source_ids["uem"] and not snapshot_bound:
                exact_checkpoint(before_statement=True)
                uem_map = {
                    str(obj.id): obj
                    for obj in list(
                        UserEvalMetric.objects.filter(
                            id__in=source_ids["uem"],
                            deleted=False,
                            template__deleted=False,
                        ).select_related("template")
                    )
                }

            # Cell counts for the evaluation columns whose run ended with
            # errored cells, so the header can say how many cells errored.
            eval_cell_counts = {}
            errored_eval_column_ids = [
                column.id
                for column in columns
                if column.source == SourceChoices.EVALUATION.value
                and column.source_id in uem_map
                and column.status in ERRORED_EVAL_COLUMN_STATUSES
            ]
            if errored_eval_column_ids:
                exact_checkpoint(before_statement=True)
                eval_cell_counts = {
                    counts["column_id"]: counts
                    for counts in Cell.objects.filter(
                        column_id__in=errored_eval_column_ids, deleted=False
                    )
                    .values("column_id")
                    .annotate(
                        total=Count("id"),
                        error=Count("id", filter=Q(status=CellStatus.ERROR.value)),
                    )
                }

            if source_ids["run_prompter"] and not snapshot_bound:
                exact_checkpoint(before_statement=True)
                run_prompter_map = {
                    str(obj.id): obj
                    for obj in list(
                        RunPrompter.objects.filter(
                            id__in=source_ids["run_prompter"], deleted=False
                        )
                    )
                }

            if source_ids["optimization"] and not snapshot_bound:
                exact_checkpoint(before_statement=True)
                optimisation_map = {
                    str(obj.id): obj
                    for obj in list(
                        OptimizationDataset.objects.filter(
                            id__in=source_ids["optimization"], deleted=False
                        )
                    )
                }

            if source_ids["experiment"] and not snapshot_bound:
                exact_checkpoint(before_statement=True)
                experiment_map = {
                    str(obj.id): obj
                    for obj in list(
                        ExperimentsTable.objects.filter(
                            id__in=source_ids["experiment"], deleted=False
                        )
                    )
                }

            # Process columns sequentially (no thread overhead needed)
            result_queue = Queue()
            for idx, column in enumerate(columns):
                exact_checkpoint()
                process_single_column(
                    column,
                    existing_column_config,
                    idx,
                    result_queue,
                    uem_map,
                    run_prompter_map,
                    optimisation_map,
                    experiment_map,
                    columns_map,
                    eval_cell_counts,
                )

            # Collect results in correct order
            results = []
            while not result_queue.empty():
                idx, result = result_queue.get()
                if result is not None:
                    results.append((idx, result))

            # Sort results by original index and append to column_config
            column_config.extend(
                [result for _, result in sorted(results, key=lambda x: x[0])]
            )

            if snapshot_bound and len(column_config) != len(columns):
                # Legacy grid reads historically omitted a column when its
                # presentation metadata failed to build. An exact import must
                # never turn that partial representation into source data.
                return Response(
                    {
                        "status": False,
                        "code": "dataset_exact_read_failed",
                        "message": (
                            "A dataset column could not be loaded exactly. "
                            "Retry the import."
                        ),
                    },
                    status=status.HTTP_503_SERVICE_UNAVAILABLE,
                )

            if column_config_only:
                dataset_config = (
                    dataset.dataset_config
                    if isinstance(dataset.dataset_config, dict)
                    else {}
                )
                file_processing_status = dataset_config.get(
                    "file_processing_status", ""
                )

                if _is_active_file_import_status(dataset_config) or (
                    len(column_config) == 0
                    and file_processing_status
                    and file_processing_status not in ["completed", "failed"]
                ):
                    return self._gm.success_response(
                        {"column_config": column_config, "is_processing_data": True}
                    )

                return self._gm.success_response({"column_config": column_config})

            # Prepare table data
            table_data = []
            processed_rows = set()
            all_cells = None
            # Paginate at DB level. Exact reads use the signed (order, UUID)
            # keyset and read one proof row; legacy grid reads retain offsets.
            if snapshot_bound:
                page_rows = rows
                if snapshot_cursor is not None:
                    page_rows = page_rows.filter(
                        Q(order__gt=snapshot_cursor.last_order)
                        | Q(
                            order=snapshot_cursor.last_order,
                            id__gt=snapshot_cursor.last_id,
                        )
                    )
                exact_checkpoint(before_statement=True)
                page_window = list(page_rows[: page_size + 1])
                paginated_rows = page_window[:page_size]
                exact_has_more = len(page_window) > page_size
            else:
                paginated_rows = list(rows[start:end])
                exact_has_more = False
            row_ids = [row.id for row in paginated_rows]

            # Fetch cells only for paginated rows
            column_ids = list(columns_map.keys())
            all_cells = Cell.objects.filter(
                row_id__in=row_ids, column_id__in=column_ids, deleted=False
            ).select_related("column")
            if snapshot_bound:
                # Keep materialization to the fields whose variable-size
                # values were preflighted below. In particular, the unused
                # Cell.column_metadata JSON must not bypass the byte fence.
                all_cells = all_cells.only(
                    "id",
                    "row_id",
                    "column_id",
                    "value",
                    "value_infos",
                    "feedback_info",
                    "status",
                    "column__id",
                    "column__data_type",
                )

            # Create a dictionary to group cells by row_id for faster lookup
            cells_by_row: dict[Any, Any] = {}
            if snapshot_bound:
                assert_dataset_table_cells_within_limits(
                    row_ids=[str(row_id) for row_id in row_ids],
                    column_ids=[str(column_id) for column_id in column_ids],
                    deadline=exact_deadline,
                )
            exact_checkpoint(before_statement=True)
            for cell in list(all_cells):
                exact_checkpoint()
                if cell.row_id not in cells_by_row:
                    cells_by_row[cell.row_id] = []
                cells_by_row[cell.row_id].append(cell)

            # Process rows
            row_processing_start = time.time()

            def process_row(row, cells_by_row, search, search_results):
                exact_checkpoint()
                if str(row.id) in processed_rows:
                    return None
                result = format_table_row(
                    row,
                    cells_by_row.get(row.id, []),
                    annotation_status=self._get_annotation_status,
                    search=search,
                    search_results=search_results,
                    checkpoint=exact_checkpoint,
                )
                processed_rows.add(str(row.id))
                return result

            # Process rows sequentially (only ~page_size rows, no thread overhead needed)
            for row in paginated_rows:
                exact_checkpoint()
                result = process_row(row, cells_by_row, search, search_results)
                if result:
                    table_data.append(result)

            # Project persisted splits onto the authorized page
            project_split_membership(table_data, dataset, request, exact_checkpoint)
            logger.info(
                f"[TIMING] Row processing: {time.time() - row_processing_start:.2f}s"
            )
            exact_checkpoint()
            # Attach each page row's import source as row_meta.source.
            from model_hub.services.row_sources import attach_row_sources

            attach_row_sources(table_data, dataset=dataset, live=True)
            attach_row_state(table_data, dataset=dataset)

            dataset_config = (
                dataset.dataset_config
                if isinstance(dataset.dataset_config, dict)
                else {}
            )
            file_processing_status = dataset_config.get("file_processing_status", "")
            is_processing_data = False
            # Readers see only the attachments their workspace may see.
            dataset_config = scoped_dataset_config(request, dataset, dataset_config)

            if _is_active_file_import_status(dataset_config) or (
                len(column_config) == 0
                and file_processing_status
                and file_processing_status not in ["completed", "failed"]
            ):
                is_processing_data = True

            if snapshot_bound:
                exact_checkpoint()
                previously_seen = (
                    snapshot_cursor.seen_rows if snapshot_cursor is not None else 0
                )
                seen_rows = previously_seen + len(paginated_rows)
                has_more = exact_has_more
                if has_more != (seen_rows < total_rows) or (
                    not has_more and seen_rows != total_rows
                ):
                    return Response(
                        {
                            "status": False,
                            "code": "dataset_snapshot_changed",
                            "message": (
                                "The dataset changed while rows were loading. "
                                "Restart the import."
                            ),
                        },
                        status=status.HTTP_409_CONFLICT,
                    )
                next_page_index = current_page + 1 if has_more else None
                next_cursor = None
                if has_more:
                    last_row = paginated_rows[-1]
                    next_cursor = encode_dataset_table_cursor(
                        dataset_id=str(dataset.id),
                        organization_id=str(dataset.organization_id),
                        workspace_id=(
                            str(dataset.workspace_id) if dataset.workspace_id else None
                        ),
                        revision=snapshot_revision,
                        page_index=next_page_index,
                        page_size=page_size,
                        seen_rows=seen_rows,
                        last_order=last_row.order,
                        last_id=str(last_row.id),
                    )
            else:
                has_more = end < total_rows
                next_page_index = current_page + 1 if has_more else None
                next_cursor = None
            synthetic_error = (
                dataset_config.get("synthetic_generation_error")
                if isinstance(dataset_config, dict)
                else None
            )
            if synthetic_error and synthetic_error not in error_messages:
                error_messages.append(synthetic_error)
            response_data: dict[str, Any] = {
                "metadata": {
                    "dataset_name": dataset.name,
                    "total_rows": total_rows,
                    "total_pages": (total_rows + page_size - 1) // page_size,
                    "page_size": page_size,
                    "current_page_index": current_page,
                    "has_more": has_more,
                    "next_page_index": next_page_index,
                    "next_cursor": next_cursor,
                    # A successful page is called exact only when it is bound
                    # to the signed MVCC revision. Bare offset pages remain
                    # truthful legacy pages, never an exact multi-click read.
                    "is_exact": snapshot_bound and not error_messages,
                    "snapshot_bound": snapshot_bound,
                    "error_messages": error_messages,
                    "status": self._get_dataset_status(
                        dataset, all_cells, deadline=exact_deadline
                    ),
                },
                "column_config": column_config,
                "table": table_data,
                "dataset_config": dataset_config,
                "synthetic_dataset": (
                    True if dataset.synthetic_dataset_config else False
                ),
                "is_processing_data": is_processing_data,
            }
            if counts is not None:
                response_data["metadata"]["counts"] = counts
            if not snapshot_bound:
                # Exact reads must perform no external I/O while their
                # repeatable-read transaction is open. These cache-backed
                # advisory fields are irrelevant to the GT importer.
                task_manager = SyntheticTaskManager()
                task_info = task_manager.get_task_info(str(dataset.id))
                if getattr(dataset, "status", None) == StatusType.FAILED.value or (
                    isinstance(task_info, dict) and task_info.get("status") == "failed"
                ):
                    response_data["synthetic_dataset_percentage"] = 100.0
                    task_error = (
                        task_info.get("error") if isinstance(task_info, dict) else None
                    )
                    if task_error and task_error not in error_messages:
                        error_messages.append(task_error)
                else:
                    synthetic_progress = task_manager.get_progress(
                        dataset_id=str(dataset.id), request_uuid=None
                    )
                    response_data["synthetic_dataset_percentage"] = synthetic_progress
                response_data["synthetic_regenerate"] = (
                    task_manager.operation_regenerate_key(
                        op="get", dataset_id=str(dataset.id)
                    )
                )
                if dataset.synthetic_dataset_config:
                    task_failed = (
                        isinstance(task_info, dict)
                        and task_info.get("status") == "failed"
                    )
                    config_failed = (
                        dataset_config.get("synthetic_generation_status") == "failed"
                    )
                    dataset_failed = (
                        getattr(dataset, "status", None) == StatusType.FAILED.value
                    )
                    if task_failed or config_failed or dataset_failed:
                        response_data["synthetic_dataset_status"] = "failed"
                        response_data["synthetic_dataset_error"] = (
                            (
                                task_info.get("error")
                                if isinstance(task_info, dict)
                                else None
                            )
                            or dataset_config.get("synthetic_generation_error")
                            or "Synthetic data generation failed. Check your configured LLM provider credentials and retry."
                        )
                    elif response_data["synthetic_dataset_percentage"] in (100, 100.0):
                        response_data["synthetic_dataset_status"] = "completed"
                        response_data["synthetic_dataset_error"] = None
                    else:
                        response_data["synthetic_dataset_status"] = "running"
                        response_data["synthetic_dataset_error"] = None

            exact_checkpoint()
            if snapshot_bound:
                assert_dataset_table_response_within_limits(response_data)
                # JSON encoding is bounded by the cap above but still belongs
                # to this action's one absolute wall.
                exact_checkpoint()
            return self._gm.success_response(response_data)

        except BoundedDatasetReadLimitExceeded as exc:
            return _bounded_dataset_error(
                status_code=413,
                code="dataset_read_limit_exceeded",
                detail=str(exc),
            )
        except DatasetTableExactLimitExceeded as exc:
            return Response(
                {
                    "status": False,
                    "code": exc.code,
                    "message": str(exc),
                },
                status=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            )
        except DatasetTableReadDeadlineExceeded:
            logger.warning(
                "exact_dataset_read_deadline_exceeded",
                dataset_id=str(dataset_id),
            )
            return Response(
                {
                    "status": False,
                    "code": "dataset_snapshot_unavailable",
                    "message": (
                        "Dataset rows could not be read within the deadline. Retry."
                    ),
                },
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        except DatabaseError:
            if exact_snapshot:
                logger.warning(
                    "exact_dataset_database_read_unavailable",
                    dataset_id=str(dataset_id),
                )
                return Response(
                    {
                        "status": False,
                        "code": "dataset_snapshot_unavailable",
                        "message": (
                            "Dataset rows could not be read within the deadline. Retry."
                        ),
                    },
                    status=status.HTTP_503_SERVICE_UNAVAILABLE,
                )
            if any(item["column_id"] == "system:language" for item in filters):
                return _bounded_dataset_error(
                    status_code=503,
                    code="dataset_read_unavailable",
                    detail=(
                        "The dataset read could not finish within the server deadline."
                    ),
                )
            logger.exception("Database error while fetching legacy dataset metadata.")
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_GET_DATASET_METADATA")
            )
        except BoundedDatasetReadDeadlineExceeded:
            return _bounded_dataset_error(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                code="dataset_read_unavailable",
                detail="The dataset read could not finish within the server deadline.",
            )
        except ExpressionError:
            logger.exception("dataset_metadata_expression_error")
            return self._gm.bad_request("Invalid filter or expression syntax.")
        except Exception as e:
            logger.exception(f"Error in fetching dataset metadata: {str(e)}")
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_GET_DATASET_METADATA")
            )

    def _get_dataset_status(self, dataset, all_cells=None, *, deadline=None):
        if all_cells is None:
            if deadline is not None:
                deadline.set_statement_timeout()
            all_cells = Cell.objects.filter(
                row__dataset=dataset, row__deleted=False, deleted=False
            )
        if all_cells:
            dataset_config = (
                dataset.dataset_config
                if isinstance(dataset.dataset_config, dict)
                else {}
            )
            synthetic_error = dataset_config.get("synthetic_generation_error")
            if synthetic_error:
                return {
                    "dataset_status": DatasetStatus.FAILED.value,
                    "reason": synthetic_error,
                }
            if dataset_config.get("dataset_source_local"):
                if deadline is not None:
                    deadline.set_statement_timeout()
                columns_status = list(
                    all_cells.filter(
                        column__data_type__in=[
                            DataTypeChoices.IMAGE.value,
                            DataTypeChoices.AUDIO.value,
                        ]
                    ).values_list("column__status", flat=True)
                )
                if columns_status and any(
                    status == StatusType.UPLOADING.value for status in columns_status
                ):
                    return {"dataset_status": DatasetStatus.PARTIAL_UPLOAD.value}

                if deadline is not None:
                    deadline.set_statement_timeout()
                failed_cells = list(
                    all_cells.filter(
                        status=CellStatus.ERROR.value,
                        column__data_type__in=[
                            DataTypeChoices.IMAGE.value,
                            DataTypeChoices.AUDIO.value,
                        ],
                    )
                )
                reasons = []
                for cell in failed_cells:
                    if deadline is not None:
                        deadline.checkpoint()
                    try:
                        value_infos = (
                            json.loads(cell.value_infos)
                            if cell.value_infos and isinstance(cell.value_infos, str)
                            else cell.value_infos
                        )
                        reasons.append(value_infos.get("reason"))
                    except (json.JSONDecodeError, AttributeError):
                        reasons.append(None)

                if failed_cells:
                    return {
                        "dataset_status": DatasetStatus.PARTIAL_EXTRACTED.value,
                        "failed_cells": len(failed_cells),
                        "reason": reasons,
                    }
                else:
                    return {"dataset_status": DatasetStatus.COMPLETED.value}
            else:
                return {"dataset_status": DatasetStatus.COMPLETED.value}
        else:
            return {"dataset_status": DatasetStatus.RUNNING.value}

    def _get_annotation_status(self, feedback_info, cell_value):
        """Helper method to determine annotation status"""
        if not isinstance(feedback_info, dict) or "annotation" not in feedback_info:
            return None

        annotation = feedback_info["annotation"]
        if not isinstance(annotation, dict):
            return None

        if not annotation.get("auto_annotate"):
            return None

        if not cell_value:
            return None

        # Auto annotation case
        if "user_id" not in annotation:
            return "auto"

        # Verified case
        if "verified" in annotation and annotation["verified"]:
            return "verified"

        # Human annotation case
        if "user_id" in annotation and (
            "verified" not in annotation or not annotation["verified"]
        ):
            return "human"

        return None


@workspace_read_only
class GetRowDataView(APIView):
    """Read an authorized dataset row; POST carries filters, never mutations."""

    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]
    # parser_classes = (MultiPartParser, FormParser, JSONParser)

    def _versioned_row_data(self, request, dataset, deadline):
        from model_hub.services.dataset_version_diff import historical_row_selection
        from model_hub.services.dataset_version_snapshot import version_history
        from model_hub.views.dataset_versions import _scoped_version_queryset

        data = request.validated_data
        deadline.before_query()
        target = (
            _scoped_version_queryset(request, dataset.id, include_counts=False)
            .filter(
                pk=data["version_id"],
            )
            .select_related(None)
            .prefetch_related(None)
            .only(
                "id",
                "dataset_id",
                "organization_id",
                "workspace_id",
            )
            .first()
        )
        if target is None:
            return self._gm.not_found("Dataset version not found")
        versions = version_history(target, deadline)
        index = next(i for i, version in enumerate(versions) if version.id == target.id)
        try:
            rows = historical_row_selection(versions, index, data, deadline=deadline)
        except serializers.ValidationError as exc:
            return self._gm.bad_request(exc.detail)
        ids = [row["row_id"] for row in rows]
        if str(data["row_id"]) not in ids:
            return self._gm.not_found("Dataset row not found.")
        index = ids.index(str(data["row_id"]))
        limit = DATASET_ROW_ADJACENCY_MAX_ROWS
        result = {
            "current": rows[index],
            "prev": {"row_id": ids[max(0, index - limit) : index][::-1]},
            "next": {"row_id": ids[index + 1 : index + 1 + limit]},
            "position": {"index": index, "total": len(ids)},
        }
        assert_dataset_table_response_within_limits(result)
        deadline.checkpoint()
        return self._gm.success_response(result)

    @validated_request(
        request_serializer=DatasetRowDataRequestSerializer,
        responses={
            200: DatasetRowDataResponseSerializer,
            413: ModelHubErrorResponseSerializer,
            503: ModelHubErrorResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
    )
    def post(self, request, dataset_id, *args, **kwargs):
        deadline = BoundedDatasetReadDeadline.start()
        try:
            with bounded_dataset_read():
                request_data = request.validated_data
                filters = request_data.get("filters", [])
                search = request_data.get("search", {})
                sort_configs = request_data.get("sort", [])
                row_id = request_data.get("row_id")

                deadline.before_query()
                dataset = (
                    _request_dataset_queryset(request).filter(id=dataset_id).first()
                )
                if dataset is None:
                    return self._gm.not_found(get_error_message("DATASET_NOT_FOUND"))

                if request_data.get("version_id"):
                    return self._versioned_row_data(request, dataset, deadline)

                rows = _request_row_queryset(request, dataset).order_by("order", "id")
                cells = Cell.no_workspace_objects.filter(
                    dataset=dataset,
                    row__dataset=dataset,
                    column__dataset=dataset,
                    row__deleted=False,
                    column__deleted=False,
                    deleted=False,
                )
                columns = readable_columns(dataset, _request_column_queryset(request))
                deadline.before_query()
                all_columns = list(
                    columns.order_by("created_at", "id")[
                        : DATASET_TABLE_EXACT_MAX_COLUMNS + 1
                    ]
                )
                assert_bounded_projection(
                    column_count=len(all_columns), page_row_count=1
                )
                columns_map = {str(column.id): column for column in all_columns}

                requested_column_ids = {
                    str(item.get("column_id"))
                    for item in [*filters, *sort_configs]
                    if isinstance(item, dict) and item.get("column_id")
                }
                unknown_column_ids = sorted(
                    requested_column_ids - set(columns_map.keys())
                )
                if unknown_column_ids:
                    return self._gm.bad_request(
                        {
                            "column_id": [
                                "Unknown or inaccessible dataset column: "
                                + ", ".join(unknown_column_ids)
                            ]
                        }
                    )

                try:
                    validate_read_columns(filters, sort_configs, columns_map)
                except serializers.ValidationError as exc:
                    return self._gm.bad_request(exc.detail)

                error_messages = []
                if filters:
                    rows = GetDatasetTableView()._apply_filters(
                        cells,
                        rows,
                        filters,
                        error_messages,
                        columns_map,
                        dataset=dataset,
                        user_id=request.user.pk,
                        deadline=deadline,
                    )
                if search:
                    # Match the grid's search over its visible columns before
                    # choosing either the current row or its next neighbors.
                    deadline.before_query()
                    rows, _ = GetDatasetTableView()._apply_search(
                        cells.filter(column_id__in=columns_map),
                        rows,
                        search,
                        dataset.id,
                        error_messages,
                    )
                if sort_configs:
                    rows = GetDatasetTableView()._apply_sorting(
                        cells, rows, sort_configs, error_messages, columns_map
                    )

                deadline.before_query()
                current_row = rows.filter(id=row_id).first()
                if current_row is None:
                    return self._gm.not_found("Dataset row not found.")

                if sort_configs:
                    sort_type = sort_configs[0].get("type", "ascending")
                    sort_value = getattr(current_row, "_dataset_sort_value", None)
                    if sort_value is None:
                        after_current = Q(
                            _dataset_sort_value__isnull=True,
                            id__gt=current_row.id,
                        )
                    else:
                        value_lookup = (
                            "_dataset_sort_value__lt"
                            if sort_type == "descending"
                            else "_dataset_sort_value__gt"
                        )
                        after_current = (
                            Q(**{value_lookup: sort_value})
                            | Q(
                                _dataset_sort_value=sort_value,
                                id__gt=current_row.id,
                            )
                            | Q(_dataset_sort_value__isnull=True)
                        )
                    next_rows = rows.filter(after_current)
                else:
                    next_rows = rows.filter(
                        Q(order__gt=current_row.order)
                        | Q(order=current_row.order, id__gt=current_row.id)
                    ).order_by("order", "id")

                deadline.before_query()
                next_row_ids = list(
                    next_rows.values_list("id", flat=True)[
                        :DATASET_ROW_ADJACENCY_MAX_ROWS
                    ]
                )

                column_ids = list(columns_map.keys())
                if connection.vendor == "postgresql":
                    assert_dataset_table_cells_within_limits(
                        row_ids=[str(row_id)],
                        column_ids=column_ids,
                        deadline=deadline,
                    )
                deadline.before_query()
                current_cells = list(
                    cells.filter(
                        row_id=row_id,
                        column_id__in=column_ids,
                    ).select_related("column")
                )

                row_data_array = {"next": {"row_id": next_row_ids or []}}
                # The row's position, as get-dataset-table sends it: the Row
                # view's header ("Row N") and its palette labels read it.
                row_data = {"row_id": str(row_id), "order": current_row.order}
                for cell in current_cells:
                    deadline.checkpoint()
                    response_time_ms = None
                    token_count = None
                    value_infos = cell.value_infos
                    try:
                        if isinstance(value_infos, str):
                            value_infos = json.loads(value_infos)
                        if isinstance(value_infos, dict):
                            raw_metadata = value_infos.get("metadata", {})
                            if isinstance(raw_metadata, str):
                                raw_metadata = json.loads(raw_metadata)
                            if isinstance(raw_metadata, dict):
                                response_time_ms = raw_metadata.get("response_time")
                                usage = raw_metadata.get("usage", {})
                                if isinstance(usage, dict):
                                    token_count = usage.get("total_tokens")
                    except (TypeError, ValueError, json.JSONDecodeError):
                        value_infos = cell.value_infos

                    row_data[str(cell.column_id)] = {
                        "cell_id": str(cell.id),
                        "cell_value": cell.value,
                        "metadata": {
                            "response_time_ms": response_time_ms,
                            "token_count": token_count,
                            "annotation": self._get_annotation_status(
                                cell.feedback_info, cell.value
                            ),
                        },
                        "status": cell.status,
                        "value_infos": value_infos,
                        "feedback_info": cell.feedback_info,
                    }

                # Attach the row's import source as row_meta.source.
                from model_hub.services.row_sources import attach_row_sources

                attach_row_sources([row_data], dataset=dataset, live=True)
                attach_row_state([row_data], dataset=dataset)
                row_data_array["current"] = row_data
                assert_dataset_table_response_within_limits(row_data_array)
                deadline.checkpoint()
                return self._gm.success_response(row_data_array)

        except (BoundedDatasetReadLimitExceeded, DatasetTableExactLimitExceeded) as e:
            return _bounded_dataset_error(
                status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                code="dataset_read_limit_exceeded",
                detail=str(e),
            )
        except (BoundedDatasetReadDeadlineExceeded, DatabaseError):
            logger.exception("Bounded row-data read failed or timed out")
            return _bounded_dataset_error(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                code="dataset_read_unavailable",
                detail="The dataset read could not finish within the server deadline.",
            )
        except ExpressionError:
            logger.exception("dataset_row_data_expression_error")
            return self._gm.bad_request("Invalid filter or expression syntax.")
        except Exception as e:
            logger.exception(f"Error in fetching dataset metadata: {str(e)}")
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_GET_DATASET_METADATA")
            )

    def _get_annotation_status(self, feedback_info, cell_value):
        """Helper method to determine annotation status"""
        if not isinstance(feedback_info, dict) or "annotation" not in feedback_info:
            return None

        annotation = feedback_info["annotation"]
        if not isinstance(annotation, dict):
            return None

        if not annotation.get("auto_annotate"):
            return None

        if not cell_value:
            return None

        # Auto annotation case
        if "user_id" not in annotation:
            return "auto"

        # Verified case
        if "verified" in annotation and annotation["verified"]:
            return "verified"

        # Human annotation case
        if "user_id" in annotation and (
            "verified" not in annotation or not annotation["verified"]
        ):
            return "human"

        return None


class GetExperimentDatasetTableView(APIView):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]
    # parser_classes = (MultiPartParser, FormParser, JSONParser)

    def is_valid_uuid4(self, s):
        try:
            val = uuid.UUID(s, version=4)
            # Ensure the string matches the canonical form
            return str(val) == s.lower()
        except (ValueError, AttributeError, TypeError):
            return False

    @validated_request(
        query_serializer=ExperimentDatasetTableQuerySerializer,
        responses={
            200: DatasetTableResponseSerializer,
            413: ModelHubErrorResponseSerializer,
            422: ModelHubErrorResponseSerializer,
            503: ModelHubErrorResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
    )
    def get(self, request, experiment_dataset_id, *args, **kwargs):
        deadline = BoundedDatasetReadDeadline.start()
        try:
            with bounded_dataset_read():
                query = request.validated_query_data
                page_size = query["page_size"]
                current_page = query["current_page_index"]
                assert_bounded_page(
                    page_size=page_size, current_page_index=current_page
                )
                start = current_page * page_size
                end = start + page_size

                deadline.before_query()
                experiment_dataset = (
                    _request_experiment_dataset_queryset(request)
                    .filter(id=experiment_dataset_id)
                    .first()
                )
                if experiment_dataset is None:
                    return self._gm.not_found(
                        get_error_message("EXPERIMENT_DATASET_NOT_FOUND")
                    )

                experiment = _scoped_experiment_for_dataset(
                    request, experiment_dataset, deadline=deadline
                )
                working_dataset_id = (
                    experiment.snapshot_dataset_id or experiment.dataset_id
                )
                deadline.before_query()
                working_dataset = (
                    _request_dataset_queryset(request)
                    .filter(id=working_dataset_id)
                    .first()
                )
                if working_dataset is None:
                    return self._gm.not_found(get_error_message("DATASET_NOT_FOUND"))

                latest_status = Cell.no_workspace_objects.filter(
                    column_id=OuterRef("pk"),
                    row__dataset=working_dataset,
                    row__deleted=False,
                    deleted=False,
                ).order_by("-created_at", "-id")
                deadline.before_query()
                raw_experiment_columns = list(
                    Column.all_objects.filter(
                        experiments_dataset_column=experiment_dataset
                    )
                    .select_related("dataset")
                    .annotate(
                        _last_cell_status=Subquery(latest_status.values("status")[:1])
                    )
                    .order_by("created_at", "id")[: DATASET_TABLE_EXACT_MAX_COLUMNS + 1]
                )
                if len(raw_experiment_columns) > DATASET_TABLE_EXACT_MAX_COLUMNS:
                    raise BoundedDatasetReadLimitExceeded(
                        "The experiment projection contains more than "
                        f"{DATASET_TABLE_EXACT_MAX_COLUMNS} columns."
                    )
                if any(
                    column.dataset_id != working_dataset.id
                    for column in raw_experiment_columns
                ):
                    raise ExperimentDatasetIntegrityError(
                        "The experiment projection contains a foreign dataset column."
                    )
                columns_in_experiment = [
                    column
                    for column in raw_experiment_columns
                    if not column.deleted and not column.name.endswith("reason")
                ]

                deadline.before_query()
                user_eval_metric = list(
                    experiment.user_eval_template_ids.select_related("template")
                    .filter(deleted=False)
                    .order_by("id")[: DATASET_TABLE_EXACT_MAX_COLUMNS + 1]
                )
                if len(user_eval_metric) > DATASET_TABLE_EXACT_MAX_COLUMNS:
                    raise BoundedDatasetReadLimitExceeded(
                        "The experiment contains more than "
                        f"{DATASET_TABLE_EXACT_MAX_COLUMNS} evaluation metrics."
                    )

                total_columns = []
                for metric in user_eval_metric:
                    deadline.checkpoint()
                    runner = EvaluationRunner(
                        user_eval_metric_id=metric.id,
                        is_only_eval=True,
                        format_output=True,
                        source="experiment",
                        source_id=metric.template.id,
                    )
                    cols_used = runner._get_all_column_ids_being_used(
                        user_eval_metric=metric
                    )
                    total_columns.extend(
                        [str(column_id) for column_id in cols_used if column_id]
                    )

                if experiment.column:
                    total_columns.append(str(experiment.column.id))
                    if experiment.column.source == SourceChoices.RUN_PROMPT.value:
                        source_id = str(experiment.column.source_id or "")
                        if not self.is_valid_uuid4(source_id):
                            raise ExperimentDatasetIntegrityError(
                                "The experiment prompt reference is invalid."
                            )
                        deadline.before_query()
                        run_prompt = (
                            RunPrompter.objects.filter(
                                _request_workspace_filter(request),
                                id=source_id,
                                organization=_request_organization(request),
                                dataset__organization=_request_organization(request),
                                dataset_id__in={
                                    experiment.dataset_id,
                                    working_dataset.id,
                                },
                                deleted=False,
                            )
                            .only("messages")
                            .first()
                        )
                        if run_prompt is None:
                            raise ExperimentDatasetIntegrityError(
                                "The experiment prompt is outside the request scope."
                            )
                        for message in run_prompt.messages or []:
                            if not isinstance(message, dict):
                                continue
                            content = message.get("content", "")
                            items = content if isinstance(content, list) else [content]
                            for item in items:
                                text = (
                                    item.get("text", "")
                                    if isinstance(item, dict)
                                    and item.get("type") == "text"
                                    else item
                                    if isinstance(item, str)
                                    else ""
                                )
                                total_columns.extend(
                                    column_id.strip()
                                    for column_id in re.findall(
                                        r"\{\{([^}]*)\}\}", text
                                    )
                                    if column_id and column_id.strip() != "None"
                                )

                valid_total_columns = {
                    value for value in total_columns if self.is_valid_uuid4(value)
                }
                deadline.before_query()
                columns_in_datasets = list(
                    _request_column_queryset(request)
                    .filter(
                        id__in=valid_total_columns,
                        dataset=working_dataset,
                    )
                    .exclude(name__endswith="reason")
                    .order_by("created_at", "id")[: DATASET_TABLE_EXACT_MAX_COLUMNS + 1]
                )

                projected_column_ids = {
                    column.id
                    for column in [*columns_in_datasets, *columns_in_experiment]
                }
                assert_bounded_projection(
                    # A linked column can appear in both the source and EDT
                    # config; both entries contribute response work.
                    column_count=len(columns_in_datasets) + len(columns_in_experiment),
                    page_row_count=page_size,
                )

                live_projected_cell = Cell.no_workspace_objects.filter(
                    row_id=OuterRef("pk"),
                    row__dataset=working_dataset,
                    column_id__in=projected_column_ids,
                    column__dataset=working_dataset,
                    column__deleted=False,
                    deleted=False,
                )
                rows = (
                    _request_row_queryset(request, working_dataset)
                    .filter(Exists(live_projected_cell))
                    .order_by("order", "id")
                )
                deadline.before_query()
                total_rows = rows.count()
                deadline.before_query()
                paginated_rows = list(rows[start:end])
                row_ids = [row.id for row in paginated_rows]

                column_config = []
                for column in columns_in_datasets:
                    column_config.append(
                        {
                            "id": str(column.id),
                            "name": column.name,
                            "origin_type": column.source,
                            "is_frozen": None,
                            "is_visible": True,
                            "data_type": column.data_type,
                            "status": "completed",
                        }
                    )

                reason_column_by_metric = {}
                for metric in user_eval_metric:
                    config = metric.template.config
                    reason_column_by_metric[str(metric.id)] = bool(
                        config.get("reason_column", False)
                        if isinstance(config, dict)
                        else False
                    )

                for column in columns_in_experiment:
                    # Global averages are deliberately not computed in the
                    # interactive row path: the legacy helper materializes the
                    # full column before this page can return.
                    average = None
                    origin_type = column.source
                    reason_column_flag = False
                    if column.source == SourceChoices.EXPERIMENT_EVALUATION.value:
                        origin_type = "evaluation"
                        source_id = column.source_id or ""
                        metric_id = (
                            source_id.split("-sourceid-")[1]
                            if "-sourceid-" in source_id
                            else source_id
                        )
                        reason_column_flag = reason_column_by_metric.get(
                            metric_id, False
                        )
                    elif (
                        column.source == SourceChoices.EXPERIMENT_EVALUATION_TAGS.value
                    ):
                        origin_type = "evaluation_tags"
                    column_config.append(
                        {
                            "id": str(column.id),
                            "name": column.name,
                            "is_frozen": None,
                            "is_visible": True,
                            "origin_type": origin_type,
                            "data_type": column.data_type,
                            "status": getattr(column, "_last_cell_status", None)
                            or "NotStarted",
                            "average_score": average,
                            "reason_column": reason_column_flag,
                        }
                    )

                cells_by_row = {
                    row.id: {"row_id": str(row.id)} for row in paginated_rows
                }
                if connection.vendor == "postgresql":
                    assert_dataset_table_cells_within_limits(
                        row_ids=[str(row_id) for row_id in row_ids],
                        column_ids=[
                            str(column_id) for column_id in projected_column_ids
                        ],
                        deadline=deadline,
                    )
                if row_ids and projected_column_ids:
                    deadline.before_query()
                    page_cells = list(
                        Cell.no_workspace_objects.filter(
                            row_id__in=row_ids,
                            row__dataset=working_dataset,
                            column_id__in=projected_column_ids,
                            column__dataset=working_dataset,
                            row__deleted=False,
                            column__deleted=False,
                            deleted=False,
                        )
                        .select_related("column")
                        .order_by("row__order", "row_id", "column_id", "id")
                    )
                else:
                    page_cells = []

                dataset_column_ids = {column.id for column in columns_in_datasets}
                experiment_column_ids = {column.id for column in columns_in_experiment}
                for cell in page_cells:
                    deadline.checkpoint()
                    row_data = cells_by_row.get(cell.row_id)
                    if row_data is None:
                        continue
                    if (
                        cell.column_id in dataset_column_ids
                        and cell.column_id not in experiment_column_ids
                    ):
                        row_data[str(cell.column_id)] = {
                            "cell_value": cell.value or "",
                            "status": "completed",
                            "metadata": {},
                        }
                        continue

                    value_infos = cell.value_infos
                    if isinstance(value_infos, str):
                        try:
                            value_infos = json.loads(value_infos)
                        except json.JSONDecodeError:
                            value_infos = {}
                    if not isinstance(value_infos, dict):
                        value_infos = {}
                    metadata = value_infos.get("metadata", {})
                    if isinstance(metadata, str):
                        try:
                            metadata = json.loads(metadata)
                        except json.JSONDecodeError:
                            metadata = {}
                    if not isinstance(metadata, dict):
                        metadata = {}
                    usage = metadata.get("usage", {})
                    if not isinstance(usage, dict):
                        usage = {}
                    cell_data = {
                        "cell_value": cell.value or "",
                        "status": (
                            cell.status.lower()
                            if hasattr(cell.status, "lower")
                            else cell.status
                        ),
                        "metadata": {
                            "response_time_ms": metadata.get("response_time", 0),
                            "token_count": usage.get("total_tokens", 0),
                            "cost": metadata.get("cost", {}),
                        },
                    }
                    if value_infos.get("reason"):
                        cell_data["value_infos"] = {"reason": value_infos["reason"]}
                    row_data[str(cell.column_id)] = cell_data

                response_data = {
                    "metadata": {
                        "dataset_name": experiment_dataset.name,
                        "experiment_id": str(experiment.id),
                        "experiment_name": experiment.name,
                        "total_rows": total_rows,
                        "total_pages": (total_rows + page_size - 1) // page_size,
                    },
                    "column_config": column_config,
                    "table": [cells_by_row[row.id] for row in paginated_rows],
                }
                assert_dataset_table_response_within_limits(response_data)
                deadline.checkpoint()
                return self._gm.success_response(response_data)

        except ExperimentDatasetIntegrityError as e:
            logger.warning("Experiment dataset integrity check failed", error=str(e))
            return _bounded_dataset_error(
                status_code=status.HTTP_409_CONFLICT,
                code="experiment_dataset_integrity_error",
                detail="The experiment dataset configuration is inconsistent.",
            )
        except BoundedDatasetPageDepthExceeded as e:
            return _bounded_dataset_error(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                code="page_depth_exceeded",
                detail=str(e),
            )
        except (BoundedDatasetReadLimitExceeded, DatasetTableExactLimitExceeded) as e:
            return _bounded_dataset_error(
                status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                code="dataset_read_limit_exceeded",
                detail=str(e),
            )
        except (BoundedDatasetReadDeadlineExceeded, DatabaseError):
            logger.exception("Bounded experiment dataset read failed or timed out")
            return _bounded_dataset_error(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                code="dataset_read_unavailable",
                detail="The dataset read could not finish within the server deadline.",
            )
        except Exception as e:
            logger.exception(f"Error in fetching experiment dataset metadata: {str(e)}")
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_GET_EXP_DATASET_METADATA")
            )


def _resolve_source_choice(raw_source: str | None) -> str | None:
    """Resolve a column source query/body param against both SourceChoices values
    (e.g. ``run_prompt``, ``others``) and enum member names (e.g. ``RUN_PROMPT``,
    ``OTHERS``), returning the canonical stored value or ``None`` if unknown."""
    if not isinstance(raw_source, str):
        return None
    normalized = raw_source.strip()
    if not normalized:
        return None
    lower = normalized.lower()
    upper = normalized.upper()
    for choice in SourceChoices:
        if choice.value.lower() == lower or choice.name.upper() == upper:
            return choice.value
    return None


class GetColumnDetailView(APIView):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    @swagger_auto_schema(
        responses={
            200: DatasetColumnDetailResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        }
    )
    def get(self, request, dataset_id, *args, **kwargs):
        try:
            dataset = _request_dataset_queryset(request).filter(id=dataset_id).first()
            exp_dataset = (
                _request_experiment_dataset_queryset(request)
                .filter(id=dataset_id)
                .first()
                if dataset is None
                else None
            )

            include_prompt = request.GET.get("include_prompt", False)
            source = request.GET.get("source", None)

            # Get column configuration
            if dataset:
                column_order = dataset.column_order or []
                if source is not None and str(source).strip() != "":
                    resolved_source = _resolve_source_choice(source)
                    if resolved_source is None:
                        return self._gm.bad_request(f"Invalid source: {source}")
                    sources = [resolved_source]
                else:
                    if not include_prompt or str(include_prompt).lower() == "false":
                        sources = [SourceChoices.OTHERS.value]
                    else:
                        sources = [
                            SourceChoices.OTHERS.value,
                            SourceChoices.RUN_PROMPT.value,
                        ]
                columns = Column.no_workspace_objects.filter(
                    dataset=dataset,
                    id__in=column_order,
                    deleted=False,
                    source__in=sources,
                ).order_by(
                    Case(
                        *[
                            When(id=uuid.UUID(col_id), then=Value(idx))
                            for idx, col_id in enumerate(column_order)
                        ],
                        default=Value(len(column_order)),
                        output_field=IntegerField(),
                    )
                )
                column_config = []

                for column in columns:
                    column_config.append(
                        {
                            "id": str(column.id),
                            "name": column.name,
                            "data_type": column.data_type,
                        }
                    )
            elif exp_dataset:
                try:
                    experiment = _scoped_experiment_for_dataset(request, exp_dataset)
                except ExperimentDatasetIntegrityError:
                    return self._gm.not_found("Dataset not found")
                columns_in_experiment = list(
                    exp_dataset.columns.filter(
                        dataset_id__in=[
                            experiment.dataset_id,
                            experiment.snapshot_dataset_id,
                        ],
                        deleted=False,
                    )
                )
                user_eval_metric = list(
                    experiment.user_eval_template_ids.filter(
                        deleted=False,
                        organization=_request_organization(request),
                    )
                )
                total_columns = []
                for metric in user_eval_metric:
                    runner = EvaluationRunner(
                        user_eval_metric_id=metric.id,
                        is_only_eval=True,
                        format_output=True,
                    )
                    cols_used = runner._get_all_column_ids_being_used(
                        user_eval_metric=metric
                    )
                    total_columns.extend(cols_used)

                if experiment.column_id:
                    total_columns.append(experiment.column_id)
                run_prompt = None
                if (
                    experiment.column_id
                    and experiment.column.source == SourceChoices.RUN_PROMPT.value
                    and experiment.column.source_id
                ):
                    run_prompt = RunPrompter.objects.filter(
                        id=experiment.column.source_id,
                        dataset=experiment.column.dataset,
                        organization=_request_organization(request),
                        deleted=False,
                    ).first()
                if run_prompt is not None:
                    # Extract all column UUIDs from messages
                    message_column_ids = []
                    for message in run_prompt.messages:
                        content = message.get("content", "")
                        if isinstance(content, list):
                            # Process all text items in the list
                            for item in content:
                                if isinstance(item, dict):
                                    text_content = item.get("text", "")
                                    # Find all UUIDs between {{ and }}
                                    column_ids = re.findall(
                                        r"\{\{([^}]*)\}\}", text_content
                                    )
                                    # Clean up any whitespace and add to list
                                    message_column_ids.extend(
                                        [col_id.strip() for col_id in column_ids]
                                    )
                        else:
                            # Handle case where content is not a list
                            if isinstance(content, dict):
                                content = content.get("text", "")
                            # Find all UUIDs between {{ and }}
                            column_ids = re.findall(r"\{\{([^}]*)\}\}", content)
                            # Clean up any whitespace and add to list
                            message_column_ids.extend(
                                [col_id.strip() for col_id in column_ids]
                            )

                    # Add unique column IDs to total_columns
                    for col_id in message_column_ids:
                        parsed = _uuid_or_none(col_id)
                        if parsed is not None:
                            total_columns.append(parsed)

                columns_in_datasets = list(
                    Column.objects.filter(
                        id__in=total_columns,  # Convert UUIDs to strings
                        deleted=False,
                        dataset=experiment.dataset,
                    ).order_by("created_at")
                )
                experiment_columns = columns_in_experiment + columns_in_datasets
                experiment_columns = [
                    experiment_column
                    for experiment_column in experiment_columns
                    if not experiment_column.name.endswith("reason")
                ]
                column_config = []

                for column in experiment_columns:
                    column_config.append({"id": str(column.id), "name": column.name})

            else:
                return self._gm.bad_request("Dataset Not Found")

            return self._gm.success_response({"columns": column_config})

        except Exception as e:
            logger.exception(f"Error in fetching column: {str(e)}")
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_GET_COLUMN")
            )


class GetDatasetsNamesView(APIView):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]
    # parser_classes = (MultiPartParser, FormParser, JSONParser)

    # def post(self, request, *args, **kwargs):
    #     try:
    #         excluded_datasets = request.data.get("excluded_dataset", [])
    #         search_text = request.data.get("search_text", "")

    #     # Query datasets for the current user's organization
    #     queryset = Dataset.objects.filter(
    #         organization=getattr(request, "organization", None) or request.user.organization, deleted=False
    #     )

    #     # Exclude specified datasets
    #     if excluded_datasets:
    #         queryset = queryset.exclude(id__in=excluded_datasets)

    #     # Apply search filter if provided
    #     if search_text:
    #         queryset = queryset.filter(name__icontains=search_text)

    #     # Format response
    #     datasets = [
    #         {"dataset_id": str(dataset.id), "name": dataset.name, "model_type": dataset.model_type}
    #         for dataset in queryset
    #     ]

    #     return self._gm.success_response({"datasets": datasets})

    # except Exception as e:
    #     import traceback
    #     traceback.print_exc()
    #     return self._gm.internal_server_error_response(str(e))
    @swagger_auto_schema(
        responses={200: DatasetNamesResponseSerializer, **MODEL_HUB_ERROR_RESPONSES}
    )
    def get(self, request, *args, **kwargs):
        try:
            excluded_datasets = request.GET.getlist("excluded_dataset", [])
            search_text = request.GET.get("search_text", "")
            include_experiments = (
                request.GET.get("include_experiments", "false").lower() == "true"
            )
            base_column_name = request.GET.get("base_column_name", None)
            datasets = []

            dataset_sources = [
                DatasetSourceChoices.DEMO.value,
                DatasetSourceChoices.BUILD.value,
                DatasetSourceChoices.OBSERVE.value,
            ]
            if base_column_name:
                base_columns = _request_column_queryset(request).filter(
                    name=base_column_name
                )
                dataset_ids = base_columns.values_list("dataset_id", flat=True)
                queryset = _request_dataset_queryset(request).filter(
                    id__in=dataset_ids,
                    source__in=dataset_sources,
                )
            else:
                queryset = _request_dataset_queryset(request).filter(
                    source__in=dataset_sources,
                )
            queryset = queryset.filter(id__in=_request_dataset_queryset(request))
            # Exclude specified datasets
            if excluded_datasets:
                queryset = queryset.exclude(id__in=excluded_datasets)

            # Apply search filter if provided
            if search_text:
                queryset = queryset.filter(name__icontains=search_text)

            # Separate annotated qs keeps the experiments subquery free of COUNT/GROUP BY.
            annotated_datasets = queryset.annotate(
                row_count=Count("row", filter=Q(row__deleted=False), distinct=True)
            ).select_related("organization")

            # Format response
            datasets.extend(
                _with_legacy_sdk_aliases(
                    {
                        "dataset_id": str(dataset.id),
                        "name": dataset.name,
                        "model_type": dataset.model_type,
                        "row_count": dataset.row_count,
                        "environment": (dataset.dataset_config or {}).get(
                            "environment"
                        ),
                        "kind": (dataset.metadata or {}).get("kind") or "rows",
                    }
                )
                for dataset in annotated_datasets
            )

            if include_experiments:
                # A quick test's hidden host is in no list, this picker included.
                experiments = without_quick_tests(
                    ExperimentsTable.objects.filter(dataset__in=queryset, deleted=False)
                ).prefetch_related(
                    Prefetch(
                        "experiments_datasets",
                        queryset=ExperimentDatasetTable.objects.filter(deleted=False),
                        to_attr="filtered_datasets",
                    )
                )

                experiments_datasets = []
                for exp in experiments:
                    experiments_datasets.extend(exp.filtered_datasets)

                # Remove duplicates using a set of IDs to maintain uniqueness
                seen_ids = set()
                unique_datasets = []
                for dataset in experiments_datasets:
                    if dataset.id not in seen_ids:
                        seen_ids.add(dataset.id)
                        unique_datasets.append(dataset)

                datasets.extend(
                    _with_legacy_sdk_aliases(
                        {"dataset_id": str(dataset.id), "name": dataset.name}
                    )
                    for dataset in unique_datasets
                )

            return self._gm.success_response({"datasets": datasets})

        except Exception as e:
            logger.exception(f"Error in fetching dataset names: {str(e)}")
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_GET_DATASETS_NAMES")
            )


class AddColumnsView(APIView):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]
    # parser_classes = (MultiPartParser, FormParser, JSONParser)

    @validated_request(
        request_serializer=DatasetAddColumnsRequestSerializer,
        responses={
            200: DatasetColumnsMutationResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
    )
    def post(self, request, dataset_id, *args, **kwargs):
        try:
            if not _request_dataset_queryset(request).filter(id=dataset_id).exists():
                return self._gm.not_found("Dataset not found")
            columns_data = request.validated_data.get("new_columns_data")

            if not columns_data or not isinstance(columns_data, list):
                return self._gm.bad_request(
                    get_error_message("MISSING_COLUMN_DATA_AS_DICT")
                )

            valid_data_types = {choice.value for choice in DataTypeChoices}

            for column in columns_data:
                col_name = column.get("name", "")
                if len(col_name) > 255:
                    return self._gm.bad_request(
                        get_error_message("COLUMN_NAME_TOO_LONG")
                    )
                col_type = column.get("data_type", "")
                if col_type and col_type not in valid_data_types:
                    return self._gm.bad_request(get_error_message("INVALID_DATA_TYPE"))

            col_names = [col.get("name", "") for col in columns_data]
            if len(col_names) != len(set(col_names)):
                return self._gm.bad_request(
                    get_error_message("DUPLICATE_COLUMN_NAMES_IN_REQUEST")
                )

            dataset = get_object_or_404(
                Dataset,
                id=dataset_id,
                organization=getattr(request, "organization", None)
                or request.user.organization,
                deleted=False,
            )

            if any(
                Column.objects.filter(
                    dataset=dataset, name=column["name"], deleted=False
                ).exists()
                for column in columns_data
            ):
                return self._gm.bad_request(get_error_message("COLUMN_NAME_EXISTS"))

            added_columns = []

            for column in columns_data:
                # Create new column
                new_column, created = Column.objects.get_or_create(
                    # id=column['id'],
                    name=column["name"],
                    data_type=column["data_type"],
                    source=(
                        column.get("source")
                        if column.get("source")
                        else SourceChoices.OTHERS.value
                    ),
                    dataset=dataset,
                )

                if created:
                    # Update column order
                    column_order = dataset.column_order or []
                    column_order.append(str(new_column.id))

                    dataset.column_order = column_order
                    dataset.save()

                    added_columns.append(new_column)

                    rows = Row.objects.filter(dataset=dataset, deleted=False)

                    if new_column.data_type == DataTypeChoices.FLOAT.value:
                        value = float(0)
                    elif new_column.data_type == DataTypeChoices.INTEGER.value:
                        value = 0
                    elif new_column.data_type == DataTypeChoices.BOOLEAN.value:
                        value = "false"
                    elif new_column.data_type == DataTypeChoices.ARRAY.value:
                        value = []
                    elif new_column.data_type == DataTypeChoices.JSON.value:
                        value = {}
                    else:
                        value = ""

                    for row in rows:
                        Cell.objects.create(
                            id=uuid.uuid4(),
                            dataset=dataset,
                            column=new_column,
                            row=row,
                            value=value,
                        )

            if len(added_columns) > 0:
                columns_data = ColumnSerializer(added_columns, many=True)
                return self._gm.success_response(
                    {
                        "message": f"{len(added_columns)} Columns added successfully",
                        "data": columns_data.data,
                    }
                )

            else:
                return self._gm.success_response("Column Already Exists")
        except Exception as e:
            logger.exception(f"Error in adding column: {str(e)}")
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_ADD_COLUMN")
            )


class AddEmptyColumnsView(APIView):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]
    # parser_classes = (MultiPartParser, FormParser, JSONParser)

    @validated_request(
        request_serializer=DatasetAddEmptyColumnsRequestSerializer,
        responses={
            200: DatasetColumnsMutationResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
    )
    def post(self, request, dataset_id, *args, **kwargs):
        try:
            num_cols = request.validated_data.get("num_cols", 0)

            dataset = _request_dataset_queryset(request).filter(id=dataset_id).first()
            if dataset is None:
                return self._gm.not_found("Dataset not found")

            added_columns = []

            for i in range(num_cols):
                # Create new column
                new_column = Column.objects.create(
                    id=str(uuid.uuid4()),
                    name=f"Column{i + 1}",
                    data_type=DataTypeChoices.TEXT.value,
                    source=SourceChoices.OTHERS.value,
                    dataset=dataset,
                )

                # Update column order
                column_order = dataset.column_order or []
                column_order.append(str(new_column.id))

                dataset.column_order = column_order
                dataset.save()

                added_columns.append(new_column)

                rows = Row.objects.filter(dataset=dataset, deleted=False)

                for row in rows:
                    Cell.objects.create(
                        id=uuid.uuid4(),
                        dataset=dataset,
                        column=new_column,
                        row=row,
                        value="",
                    )

            if len(added_columns) > 0:
                columns_data = ColumnSerializer(added_columns, many=True)
                return self._gm.success_response(
                    {
                        "message": f"{len(added_columns)} Columns added successfully",
                        "data": columns_data.data,
                    }
                )

            else:
                return self._gm.success_response("Column Already Exists")
        except Exception as e:
            logger.exception(f"Error in adding empty column: {str(e)}")
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_ADD_EMPTY_COLUMN")
            )


class GetCellDataView(APIView):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    @validated_request(
        request_serializer=DatasetCellDataRequestSerializer,
        responses={200: DatasetCellDataResponseSerializer, **MODEL_HUB_ERROR_RESPONSES},
    )
    def post(self, request, *args, **kwargs):
        try:
            # Get request parameters
            row_ids = request.validated_data.get("row_ids", [])
            column_ids = request.validated_data.get("column_ids", [])

            if not row_ids or not column_ids:
                return self._gm.bad_request("Both row_ids and column_ids are required")

            rows = _request_row_queryset(request).filter(id__in=row_ids)
            columns = _request_column_queryset(request).filter(id__in=column_ids)
            # Preserve partial results for stale/deleted IDs, but reject foreign IDs.
            owned_datasets = Dataset.all_objects.filter(
                _request_workspace_filter(request),
                organization=_request_organization(request),
            )
            if (
                Row.all_objects.filter(id__in=row_ids)
                .exclude(dataset__in=owned_datasets)
                .exists()
                or Column.all_objects.filter(id__in=column_ids)
                .exclude(dataset__in=owned_datasets)
                .exists()
            ):
                return self._gm.not_found("Cells not found")

            from model_hub.utils.workspace_scope import request_workspace_filter

            cells = Cell.objects.filter(
                request_workspace_filter(
                    request, field_name="column__dataset__workspace"
                ),
                row_id__in=rows.values("id"),
                column_id__in=columns.values("id"),
                deleted=False,
            ).select_related("column")

            # Organize data by row_id and column_id
            result = {}
            for cell in cells:
                row_id = str(cell.row_id)
                column_id = str(cell.column_id)

                if row_id not in result:
                    result[row_id] = {}

                value_infos = {}

                if cell.value_infos:
                    try:
                        value_infos = json.loads(cell.value_infos)

                    except Exception:
                        value_infos = cell.value_infos

                result[row_id][column_id] = {
                    "cell_value": cell.value,
                    "status": cell.status,
                    "value_infos": value_infos,
                    "feedback_info": cell.feedback_info,
                }

            return self._gm.success_response(result)

        except Exception as e:
            logger.exception(f"Error in fetching specific cells: {str(e)}")
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_GET_CELLS")
            )


@row_activity_requests
class AddStaticColumnView(APIView):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]
    # parser_classes = (MultiPartParser, FormParser, JSONParser)

    @validated_request(
        request_serializer=DatasetStaticColumnRequestSerializer,
        responses={
            200: DevelopDatasetMessageResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
    )
    def post(self, request, dataset_id, *args, **kwargs):
        try:
            with transaction.atomic():
                if (
                    not _request_dataset_queryset(request)
                    .filter(id=dataset_id)
                    .exists()
                ):
                    return self._gm.not_found("Dataset not found")
                new_column_name = request.validated_data.get("new_column_name")
                column_type = request.validated_data.get("column_type")
                source = request.validated_data.get("source")
                # "none" / null: the column has no role.
                role = request.validated_data.get("role")
                role = None if role in (None, "none") else role
                column_source = (
                    source
                    if source and getattr(SourceChoices, source, None)
                    else SourceChoices.OTHERS.value
                )
                if role and column_source != SourceChoices.OTHERS.value:
                    return self._gm.bad_request(
                        "Only data columns can take a role (input, expected, metadata)."
                    )

                if len(new_column_name) > 255:
                    return self._gm.bad_request(
                        get_error_message("COLUMN_NAME_TOO_LONG")
                    )

                valid_data_types = {choice.value for choice in DataTypeChoices}
                if column_type not in valid_data_types:
                    return self._gm.bad_request(get_error_message("INVALID_DATA_TYPE"))

                dataset = Dataset.objects.filter(
                    id=dataset_id,
                    organization=getattr(request, "organization", None)
                    or request.user.organization,
                    deleted=False,
                ).first()
                if dataset is None:
                    return self._gm.not_found("Dataset not found")

                if Column.objects.filter(
                    name=new_column_name,
                    dataset=dataset,
                    deleted=False,
                    dataset__organization=getattr(request, "organization", None)
                    or request.user.organization,
                ).exists():
                    return self._gm.bad_request(get_error_message("COLUMN_NAME_EXISTS"))

                # Create new column
                new_column = Column.objects.create(
                    id=uuid.uuid4(),
                    name=new_column_name,
                    data_type=column_type,
                    source=(
                        _resolve_source_choice(source) or SourceChoices.OTHERS.value
                    ),
                    dataset=dataset,
                )

                # Update column order
                column_order = dataset.column_order or []
                column_order.append(str(new_column.id))
                dataset.column_order = column_order
                column_settings = {"is_visible": True, "is_frozen": None}
                if role:
                    column_settings["role"] = role
                column_config = dict(dataset.column_config or {})
                column_config[str(new_column.id)] = column_settings
                dataset.column_config = column_config
                dataset.save()

                # # for each row, create a cell with the new column and set the value to None
                rows = list(Row.objects.filter(dataset=dataset, deleted=False))

                # Prepare list of Cell instances (not saved yet)
                cells_to_create = [
                    Cell(
                        id=uuid.uuid4(),
                        dataset=dataset,
                        column=new_column,
                        row=row,
                        value=None,
                    )
                    for row in rows
                ]

                # Bulk create all cells in one query
                Cell.objects.bulk_create(cells_to_create)

            return self._gm.success_response("Column added successfully")

        except Http404:
            raise
        except Exception as e:
            logger.exception(f"Error in adding static column: {str(e)}")
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_ADD_STATIC_COLUMN")
            )


@row_activity_requests
class AddMultipleStaticColumnsView(APIView):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    @validated_request(
        request_serializer=DatasetMultipleStaticColumnsRequestSerializer,
        responses={
            200: DevelopDatasetMessageResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
    )
    def post(self, request, dataset_id, *args, **kwargs):
        """
        Add multiple static columns to a dataset at once.

        Expected request data:
        {
            "columns": [
                {
                    "new_column_name": "column1",
                    "column_type": "string",
                    "source": "OTHERS"  # optional
                },
                {
                    "new_column_name": "column2",
                    "column_type": "number",
                    "source": "OTHERS"  # optional
                }
            ]
        }
        """
        try:
            with transaction.atomic():
                if (
                    not _request_dataset_queryset(request)
                    .filter(id=dataset_id)
                    .exists()
                ):
                    return self._gm.not_found("Dataset not found")
                columns_data = request.validated_data.get("columns", [])

                if not columns_data or not isinstance(columns_data, list):
                    return self._gm.bad_request(
                        get_error_message("MISSING_COLUMNS_DATA")
                    )

                if len(columns_data) == 0:
                    return self._gm.bad_request("At least one column must be provided")

                # Validate all column data first
                new_column_names = []
                column_types = []
                sources = []

                for idx, column_data in enumerate(columns_data):
                    new_column_name = column_data.get("new_column_name")
                    column_type = column_data.get("column_type")
                    source = column_data.get("source")

                    if not new_column_name or not column_type:
                        return self._gm.bad_request(
                            f"Column at index {idx}: {get_error_message('MISSING_COLUMN_NAME_AND_TYPE')}"
                        )

                    new_column_names.append(new_column_name)
                    column_types.append(column_type)
                    sources.append(
                        _resolve_source_choice(source) or SourceChoices.OTHERS.value
                    )

                # Check for duplicate names in the request
                if len(new_column_names) != len(set(new_column_names)):
                    return self._gm.bad_request(
                        "Duplicate column names found in request"
                    )

                dataset = get_object_or_404(
                    Dataset,
                    id=dataset_id,
                    organization=getattr(request, "organization", None)
                    or request.user.organization,
                    deleted=False,
                )

                # Check if any column names already exist
                existing_columns = Column.objects.filter(
                    name__in=new_column_names,
                    dataset=dataset,
                    deleted=False,
                    dataset__organization=getattr(request, "organization", None)
                    or request.user.organization,
                ).values_list("name", flat=True)

                if existing_columns:
                    return self._gm.bad_request(
                        f"Column name(s) already exist: {', '.join(existing_columns)}"
                    )

                # Create all new columns in bulk
                new_columns = []
                for name, col_type, source in zip(
                    new_column_names, column_types, sources, strict=False
                ):
                    new_columns.append(
                        Column(
                            id=uuid.uuid4(),
                            name=name,
                            data_type=col_type,
                            source=source,
                            dataset=dataset,
                        )
                    )

                # Bulk create all columns
                created_columns = Column.objects.bulk_create(new_columns)

                # Update column order and column config for all new columns
                column_order = dataset.column_order or []
                column_config = dataset.column_config or {}

                for column in created_columns:
                    column_order.append(str(column.id))
                    column_config[str(column.id)] = {
                        "is_visible": True,
                        "is_frozen": None,
                    }

                dataset.column_order = column_order
                dataset.column_config = column_config
                dataset.save()

                # Get all rows for the dataset
                rows = list(Row.objects.filter(dataset=dataset, deleted=False))

                # Prepare all cells for bulk creation
                # For each row, create a cell for each new column
                cells_to_create = []
                for row in rows:
                    for column in created_columns:
                        cells_to_create.append(
                            Cell(
                                id=uuid.uuid4(),
                                dataset=dataset,
                                column=column,
                                row=row,
                                value=None,
                            )
                        )

                # Bulk create all cells in one query
                Cell.objects.bulk_create(cells_to_create)

                return self._gm.success_response("Columns added successfully")

        except Exception as e:
            logger.exception(f"Error in adding multiple static columns: {str(e)}")
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_ADD_STATIC_COLUMNS")
            )


@row_activity_requests
class DeleteColumnView(APIView):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]
    # parser_classes = (MultiPartParser, FormParser, JSONParser)

    @swagger_auto_schema(
        responses={
            200: DevelopDatasetMessageResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        }
    )
    def delete(self, request, dataset_id, column_id, *args, **kwargs):
        try:
            now = timezone.now()
            dataset = _request_dataset_or_legacy_owner(request, dataset_id)
            if dataset is None:
                return self._gm.not_found("Dataset not found")
            column = get_object_or_404(Column, id=column_id, dataset=dataset)

            # Delete associated source model based on source type
            if column.source_id:
                if column.source == SourceChoices.RUN_PROMPT.value:
                    RunPrompter.objects.filter(id=column.source_id).update(
                        deleted=True, deleted_at=now
                    )
                    # Clean up derived variables from associated prompt versions
                    try:
                        run_prompter = RunPrompter.objects.filter(
                            id=column.source_id
                        ).first()
                        if run_prompter and run_prompter.prompt_id:
                            # Get all versions for this prompt and clean up derived variables
                            prompt_versions = PromptVersion.objects.filter(
                                original_template_id=run_prompter.prompt_id,
                                deleted=False,
                            )
                            for version in prompt_versions:
                                if cleanup_derived_variables_for_column(
                                    version, column.name
                                ):
                                    version.save(update_fields=["metadata"])
                    except Exception as cleanup_error:
                        logger.warning(
                            f"Failed to cleanup derived variables for column {column.name}: {cleanup_error}"
                        )
                if column.source == SourceChoices.EVALUATION.value:
                    eval_metric = UserEvalMetric.objects.filter(
                        id=column.source_id
                    ).first()
                    if eval_metric and eval_metric.status in (
                        StatusType.RUNNING.value,
                        StatusType.NOT_STARTED.value,
                        StatusType.EXPERIMENT_EVALUATION.value,
                    ):
                        try:
                            from tfc.utils.distributed_state import (
                                evaluation_tracker,
                            )

                            evaluation_tracker.request_cancel(
                                eval_metric.id, reason="eval_column_deleted"
                            )
                        except Exception:
                            pass
                        from model_hub.utils.eval_cell_status import (
                            mark_eval_cells_stopped,
                        )

                        mark_eval_cells_stopped(
                            eval_metric,
                            reason="Evaluation column deleted by user",
                        )
                    if eval_metric:
                        eval_metric.deleted = True
                        eval_metric.deleted_at = now
                        eval_metric.save(update_fields=["deleted", "deleted_at"])
                if column.source == SourceChoices.ANNOTATION_LABEL.value:
                    source_parts = column.source_id.split("-sourceid-")

                    annotation_id = source_parts[0]
                    label_id = source_parts[1]

                    annotation = Annotations.objects.get(id=annotation_id)
                    label = AnnotationsLabels.objects.get(id=label_id)

                    columns_to_delete = Column.objects.filter(
                        dataset=dataset,
                        source_id=f"{annotation.id}-sourceid-{label.id}",
                        deleted=False,
                    )

                    Cell.objects.filter(column__in=columns_to_delete).update(
                        deleted=True, deleted_at=timezone.now()
                    )

                    for col in columns_to_delete:
                        if str(col.id) in dataset.column_order:
                            dataset.column_order.remove(str(col.id))
                        if str(col.id) in dataset.column_config:
                            del dataset.column_config[str(col.id)]
                        annotation.columns.remove(col)

                    annotation.labels.remove(label)
                    columns_to_delete.update(deleted=True, deleted_at=now)

                    annotation.save()
                    dataset.save()

            from model_hub.services.column_service import (
                delete_eval_column_and_dependents,
            )

            organization_id = (
                getattr(request, "organization", None) or request.user.organization
            ).id
            with transaction.atomic():
                delete_eval_column_and_dependents(column, organization_id)

            return self._gm.success_response("Column deleted successfully")

        except Http404:
            raise
        except Exception as e:
            logger.exception(f"Error in deleting the column: {str(e)}")
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_DELETE_COLUMN")
            )


@row_activity_requests
class DeleteRowView(APIView):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]
    # parser_classes = (MultiPartParser, FormParser, JSONParser)

    def delete(self, request, dataset_id, *args, **kwargs):
        try:
            now = timezone.now()
            dataset = _request_dataset_or_legacy_owner(request, dataset_id)
            if dataset is None:
                return self._gm.not_found("Dataset not found")
            workspace = (
                dataset.workspace
                or getattr(request, "workspace", None)
                or get_current_workspace()
            )
            from tfc.utils.base_viewset import withholds_workspace_rows

            legacy_owner_allowed = (
                workspace is None
                and dataset.workspace_id is None
                and dataset.user_id == request.user.id
                and request.user.organization_id == dataset.organization_id
                and not withholds_workspace_rows(request)
            )
            if not legacy_owner_allowed and (
                not request.user.can_access_organization(dataset.organization)
                or workspace is None
                or not request.user.can_write_to_workspace(workspace)
            ):
                return self._gm.forbidden_response("Workspace write access required.")
            row_ids = request.data.get("row_ids", [])
            selected_all_rows = request.data.get("selected_all_rows", False)

            if not row_ids and not selected_all_rows:
                return self._gm.bad_request(get_error_message("MISSING_ROW_IDS"))

            # Validate that provided row IDs exist in this dataset
            if not selected_all_rows and row_ids:
                existing_count = Row.objects.filter(
                    id__in=row_ids, dataset=dataset, deleted=False
                ).count()
                if existing_count != len(row_ids):
                    return self._gm.bad_request(
                        "Some row IDs were not found in this dataset"
                    )

            if selected_all_rows:
                if row_ids and len(row_ids) > 0:
                    Row.objects.filter(dataset=dataset, deleted=False).exclude(
                        id__in=row_ids
                    ).update(deleted=True, deleted_at=now)
                    Cell.objects.filter(dataset=dataset).exclude(
                        row_id__in=row_ids
                    ).update(deleted=True, deleted_at=now)
                else:
                    Row.objects.filter(dataset=dataset, deleted=False).update(
                        deleted=True, deleted_at=now
                    )
                    Cell.objects.filter(dataset=dataset).update(
                        deleted=True, deleted_at=now
                    )
            else:
                Row.objects.filter(id__in=row_ids, dataset=dataset).update(
                    deleted=True, deleted_at=now
                )
                Cell.objects.filter(row_id__in=row_ids, dataset=dataset).update(
                    deleted=True, deleted_at=now
                )

            annotations = Annotations.objects.filter(dataset=dataset, deleted=False)

            for annot in annotations:
                for label in annot.labels.all():
                    if label.type == "text":
                        existing_metadata = label.metadata or {}
                        existing_metadata[str(dataset.id)] = {}
                        label.metadata = existing_metadata
                        label.save(update_fields=["metadata"])

            return self._gm.success_response("Row deleted successfully")

        except Http404:
            raise
        except Exception as e:
            logger.exception(f"Error in deleting the row: {str(e)}")
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_DELETE_ROW")
            )


@row_activity_requests
class AddEmptyRowsView(APIView):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]
    # parser_classes = (MultiPartParser, FormParser, JSONParser)

    @validated_request(
        request_serializer=DatasetAddEmptyRowsRequestSerializer,
        responses={
            200: DevelopDatasetMessageResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
    )
    def post(self, request, dataset_id, *args, **kwargs):
        try:
            from model_hub.services.dataset_validators import validate_num_rows

            num_rows, num_rows_err = validate_num_rows(
                request.validated_data.get("num_rows", 1), max_allowed=100
            )
            if num_rows_err:
                return self._gm.bad_request(num_rows_err)

            # Get dataset and verify it exists
            dataset = _request_dataset_queryset(request).filter(id=dataset_id).first()
            if dataset is None:
                return self._gm.not_found("Dataset not found")
            organization = (
                getattr(request, "organization", None) or request.user.organization
            )
            # --- Row Limit Check Start ---
            existing_rows_count = Row.objects.filter(
                dataset=dataset, deleted=False
            ).count()
            prospective_total = existing_rows_count + num_rows
            if log_and_deduct_cost_for_resource_request is not None:
                call_log_row = log_and_deduct_cost_for_resource_request(
                    organization,
                    api_call_type=APICallTypeChoices.ROW_ADD.value,
                    config={"total_rows": prospective_total},
                    workspace=request.workspace,
                )
                if (
                    call_log_row is None
                    or call_log_row.status == APICallStatusChoices.RESOURCE_LIMIT.value
                ):
                    return dataset_row_limit_reached_response(ROW_LIMIT_REACHED_MESSAGE)
                call_log_row.status = APICallStatusChoices.SUCCESS.value
                call_log_row.save()

            # Get all columns for this dataset
            columns = Column.objects.filter(dataset=dataset, deleted=False).exclude(
                source__in=[
                    SourceChoices.EXPERIMENT.value,
                    SourceChoices.EXPERIMENT_EVALUATION.value,
                    SourceChoices.EXPERIMENT_EVALUATION_TAGS.value,
                ]
            )

            last_row = (
                Row.all_objects.filter(dataset=dataset).order_by("-order").first()
            )
            if last_row:
                max_order = last_row.order
            else:
                max_order = -1

            # Create new rows and cells
            for i in range(num_rows):
                # Create row
                new_row = Row.objects.create(
                    id=uuid.uuid4(), dataset=dataset, order=max_order + 1 + i
                )

                # Create empty cells for each column
                for column in columns:
                    Cell.objects.create(
                        id=uuid.uuid4(),
                        dataset=dataset,
                        column=column,
                        row=new_row,
                        value=None,
                    )

            return self._gm.success_response(
                f"Successfully added {num_rows} empty row(s)"
            )

        except Http404:
            raise
        except Exception as e:
            logger.exception(f"Error in adding empty rows: {str(e)}")
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_ADD_EMPTY_ROWS")
            )


@row_activity_requests
class AddSDKRowsView(APIView):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    @validated_request(
        request_serializer=DatasetSdkRowsRequestSerializer,
        responses={200: DatasetSdkRowsResponseSerializer, **MODEL_HUB_ERROR_RESPONSES},
    )
    def post(self, request, *args, **kwargs):
        try:
            dataset_name = request.validated_data.get("dataset_name")
            dataset_id = request.validated_data.get("dataset_id")
            user_organization = (
                getattr(request, "organization", None) or request.user.organization
            )

            # Get dataset and verify it exists
            if not dataset_name:
                dataset = Dataset.objects.filter(
                    id=dataset_id,
                    deleted=False,
                    organization=user_organization,
                ).first()
            else:
                dataset = Dataset.objects.filter(
                    name=dataset_name,
                    deleted=False,
                    organization=user_organization,
                ).first()
            if not dataset:
                return self._gm.not_found(get_error_message("DATASET_NOT_FOUND"))

            serialized_datset = DatasetSerializer(dataset)

            # --- Row Limit Check Start ---
            existing_rows_count = Row.objects.filter(
                dataset=dataset, deleted=False
            ).count()
            if log_and_deduct_cost_for_resource_request is not None:
                call_log_row = log_and_deduct_cost_for_resource_request(
                    getattr(request, "organization", None) or request.user.organization,
                    api_call_type=APICallTypeChoices.ROW_ADD.value,
                    config={"total_rows": existing_rows_count},
                    workspace=request.workspace,
                )
                if (
                    call_log_row is None
                    or call_log_row.status == APICallStatusChoices.RESOURCE_LIMIT.value
                ):
                    return dataset_row_limit_reached_response(ROW_LIMIT_REACHED_MESSAGE)
                call_log_row.status = APICallStatusChoices.SUCCESS.value
                call_log_row.save()
            # --- Row Limit Check End ---

            (
                CURL_ADD_COLUMN_REQUEST,
                _,
                TYPESCRIPT_ADD_COLUMNS,
                _,
            ) = get_curl_ts_code(
                dataset_id=dataset.id,
                api_key=SDK_API_KEY_PLACEHOLDER,
                secret_key=SDK_SECRET_KEY_PLACEHOLDER,
                dataset_name=dataset.name,
            )

            # The add-rows examples write the columns people fill in, in the
            # order the dataset shows them: the server refuses a row that names
            # a column the dataset does not have.
            data_columns = list(
                Column.objects.filter(
                    dataset=dataset,
                    deleted=False,
                    source=SourceChoices.OTHERS.value,
                ).order_by("created_at")
            )
            position = {
                column_id: index
                for index, column_id in enumerate(dataset.column_order or [])
            }
            data_columns.sort(
                key=lambda column: position.get(str(column.id), len(position))
            )
            python_add_row, typescript_add_row, curl_add_row = get_add_rows_code(
                dataset_id=dataset.id,
                dataset_name=dataset.name,
                columns=[(column.name, column.data_type) for column in data_columns],
                api_key=SDK_API_KEY_PLACEHOLDER,
                secret_key=SDK_SECRET_KEY_PLACEHOLDER,
            )

            response = {
                "api_keys": {
                    "api_key": SDK_API_KEY_PLACEHOLDER,
                    "secret_key": SDK_SECRET_KEY_PLACEHOLDER,
                },
                "dataset": serialized_datset.data,
                "code": {
                    "python_add_row": python_add_row,
                    "python_add_col": get_python_add_columns_code(
                        dataset.name,
                        SDK_API_KEY_PLACEHOLDER,
                        SDK_SECRET_KEY_PLACEHOLDER,
                    ),
                    "typescript_add_col": TYPESCRIPT_ADD_COLUMNS,
                    "typescript_add_row": typescript_add_row,
                    "curl_add_col": CURL_ADD_COLUMN_REQUEST,
                    "curl_add_row": curl_add_row,
                },
            }

            return self._gm.success_response(response)

        except Exception as e:
            logger.exception(f"Error in adding sdk rows: {str(e)}")
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_ADD_SDK_ROWS")
            )


@row_activity_requests
class ManuallyCreateDatasetView(APIView):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    @validated_request(
        request_serializer=ManualDatasetCreateRequestSerializer,
        responses={
            200: ManualDatasetCreateResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
            503: DatasetLimitCheckFailedErrorSerializer,
        },
    )
    def post(self, request, *args, **kwargs):
        try:
            # Get and validate input parameters
            dataset_name = request.validated_data.get("dataset_name")
            number_of_rows = request.validated_data.get("number_of_rows", 1)
            number_of_columns = request.validated_data.get("number_of_columns", 1)
            organization = (
                getattr(request, "organization", None) or request.user.organization
            )

            if not dataset_name:
                return self._gm.bad_request(get_error_message("MISSING_DATASET_NAME"))

            from model_hub.validators.dataset_validators import (
                validate_dataset_name_unique,
                validate_row_column_bounds,
            )

            try:
                validate_dataset_name_unique(dataset_name, organization)
            except Exception as validation_err:
                return self._gm.bad_request(str(validation_err.detail[0]))

            if number_of_rows < 0 or number_of_columns <= 0:
                return self._gm.bad_request(
                    get_error_message("INVALID_ROW_OR_COLUMN_COUNT")
                )

            # Enforce upper bounds (aligned with UI: max 100 rows, 100 columns)
            try:
                validate_row_column_bounds(
                    rows=number_of_rows, columns=number_of_columns
                )
            except Exception as validation_err:
                return self._gm.bad_request(str(validation_err.detail[0]))

            if log_and_deduct_cost_for_resource_request is not None:
                call_log_row_entry = log_and_deduct_cost_for_resource_request(
                    organization,
                    api_call_type=APICallTypeChoices.DATASET_ADD.value,
                    workspace=request.workspace,
                )
                refusal = dataset_add_refusal(call_log_row_entry)
                if refusal is not None:
                    return refusal
                call_log_row_entry.status = APICallStatusChoices.SUCCESS.value
                call_log_row_entry.save()

            # A schema-only dataset does not consume any rows.
            if number_of_rows and log_and_deduct_cost_for_resource_request is not None:
                call_log_row = log_and_deduct_cost_for_resource_request(
                    organization,
                    api_call_type=APICallTypeChoices.ROW_ADD.value,
                    config={"total_rows": number_of_rows},
                    workspace=request.workspace,
                )
                if (
                    call_log_row is None
                    or call_log_row.status == APICallStatusChoices.RESOURCE_LIMIT.value
                ):
                    return dataset_row_limit_reached_response(ROW_LIMIT_REACHED_MESSAGE)
                call_log_row.status = APICallStatusChoices.SUCCESS.value
                call_log_row.save()

            from model_hub.views.datasets.create.blank_grid import create_blank_grid

            column_specs = request.validated_data.get("columns")
            if column_specs is None:
                column_specs = [
                    {"name": f"Column {index + 1}", "type": DataTypeChoices.TEXT.value}
                    for index in range(number_of_columns)
                ]
            dataset = create_blank_grid(
                name=dataset_name,
                organization=organization,
                workspace=request.workspace,
                user=request.user,
                row_count=number_of_rows,
                columns=column_specs,
                kind=request.validated_data.get("kind"),
                environment=request.validated_data.get("environment"),
            )
            return self._gm.success_response(
                {
                    "message": "Dataset created successfully",
                    "dataset_id": str(dataset.id),
                    "rows_created": number_of_rows,
                    "columns_created": number_of_columns,
                }
            )

        except ValueError:
            return self._gm.bad_request(get_error_message("INVALID_NUMBER_FORMAT"))
        except Exception as e:
            logger.exception(f"Error in creating dataset: {str(e)}")
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_CREATE_DATASET")
            )


@row_activity_requests
class AddDataRowsView(APIView):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]
    # parser_classes = (MultiPartParser, FormParser, JSONParser)

    def _taken_row_id_refusal(self, dataset, rows, upsert=False):
        """409 for an id already in this dataset, 400 for one held elsewhere.

        An upsert accepts a live row of this dataset (it is updated) and refuses
        a deleted one like a foreign id.

        The lookup is unscoped on purpose: a primary key is global, and an id
        in another workspace must not reach the insert. Soft-deleted rows still
        hold their id. The refusal never says which dataset holds a foreign id.
        """
        supplied = [row["id"] for row in rows if row.get("id") is not None]
        if len(set(supplied)) != len(supplied):
            return self._gm.bad_request("Row ids must be unique within a request.")
        if not supplied:
            return None
        held = {
            row_id: (holder, deleted)
            for row_id, holder, deleted in Row._base_manager.filter(
                id__in=supplied
            ).values_list("id", "dataset_id", "deleted")
        }
        holders = {row_id: holder for row_id, (holder, _) in held.items()}
        if any(holder != dataset.id for holder in holders.values()) or (
            upsert and any(deleted for _, deleted in held.values())
        ):
            return self._gm.bad_request(
                "A row id in the request is not available. Use a different id."
            )
        if holders and not upsert:
            taken = ", ".join(str(row_id) for row_id in sorted(holders, key=str))
            return self._gm.custom_error_response(
                status.HTTP_409_CONFLICT,
                f"Row id already exists in this dataset: {taken}",
            )
        return None

    @staticmethod
    def _prepared_cell(column, cell_data, dataset_id, uploaded=None):
        """The stored value, value_infos and metadata for one submitted cell."""
        cell_value = ""
        cell_value_infos = None
        column_metadata = {}

        if cell_data is not None:
            cell_value = cell_data.get("value", "")

            if column.data_type == DataTypeChoices.IMAGE.value and cell_value:
                image_key = f"images/{dataset_id}/{uuid.uuid4()}"
                try:
                    cell_value = upload_image_to_s3(
                        cell_data.get("value", ""),
                        bucket_name="fi-customer-data-dev",
                        object_key=image_key,
                    )
                except Exception as e:
                    logger.error(
                        f"Error processing {column.data_type} for column {column.name}: {str(e)}"  # noqa: G004
                    )
                    raise _MediaUploadError(
                        _media_upload_failure_message("image", e)
                    ) from e
                _record_media_upload(uploaded, cell_value, image_key)

            elif column.data_type == DataTypeChoices.AUDIO.value and cell_value:
                audio_key = f"audio/{dataset_id}/{uuid.uuid4()}"
                try:
                    cell_value, duration = upload_audio_to_s3_duration(
                        cell_data.get("value", ""),
                        bucket_name="fi-customer-data-dev",
                        object_key=audio_key,
                    )
                except Exception as e:
                    logger.error(
                        f"Error processing {column.data_type} for column {column.name}: {str(e)}"  # noqa: G004
                    )
                    raise _MediaUploadError(
                        _media_upload_failure_message("audio", e)
                    ) from e
                _record_media_upload(uploaded, cell_value, audio_key)
                value_infos: dict[str, Any] = {}
                column_metadata = {"audio_duration_seconds": duration}
                cell_value_infos = json.dumps(value_infos)

            elif column.data_type == DataTypeChoices.DOCUMENT.value and cell_value:
                # Handle document processing similar to image/audio
                doc_key = f"documents/{dataset_id}/{uuid.uuid4()}"
                name = cell_value
                try:
                    cell_value = upload_document_to_s3(
                        cell_value,
                        bucket_name="fi-customer-data-dev",
                        object_key=doc_key,
                    )
                except Exception as e:
                    logger.error(
                        f"Error processing {column.data_type} for column {column.name}: {str(e)}"
                    )
                    raise _MediaUploadError(
                        _media_upload_failure_message("document", e)
                    ) from e
                _record_media_upload(uploaded, cell_value, doc_key)
                cell_value_infos = json.dumps({"document_name": name})
        return cell_value, cell_value_infos, column_metadata

    @validated_request(
        request_serializer=DatasetAddRowsRequestSerializer,
        responses={
            200: DatasetAddRowsResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
    )
    def post(self, request, dataset_id: str, *args, **kwargs):
        dataset = None
        upsert = request.validated_data.get("mode", "insert") == "upsert"
        try:
            rows = request.validated_data.get("rows", [])
            if not rows:
                return self._gm.bad_request(get_error_message("DATA_MISSING"))
            # The dataset's declared transformations run before the schema check.
            if transform_target := (
                _request_dataset_queryset(request).filter(id=dataset_id).first()
            ):
                transform_added_rows(transform_target, rows)
            # Validate the complete batch before any persistent side effect.
            if refusal := added_rows_refusal(request, dataset_id, rows):
                return refusal

            dataset = _request_dataset_queryset(request).filter(id=dataset_id).first()
            if dataset is None:
                return self._gm.not_found("Dataset not found")

            columns = list(
                Column.objects.filter(dataset=dataset, deleted=False).exclude(
                    source__in=[
                        SourceChoices.EXPERIMENT.value,
                        SourceChoices.EXPERIMENT_EVALUATION.value,
                        SourceChoices.EXPERIMENT_EVALUATION_TAGS.value,
                    ]
                )
            )
            writable_names = {column.name for column in columns}
            for index, row_data in enumerate(rows):
                unknown = sorted(
                    {cell["column_name"] for cell in row_data["cells"]} - writable_names
                )
                if unknown:
                    return self._gm.bad_request(
                        f"Row {index + 1}: unknown or non-writable columns: "
                        f"{', '.join(unknown)}. Create the columns before adding rows."
                    )

            # Normalize the complete batch before billing or creating any rows.
            column_types = {column.name: column.data_type for column in columns}
            try:
                for row_data in rows:
                    for cell_data in row_data.get("cells", []):
                        name = cell_data["column_name"]
                        if name in column_types:
                            cell_data["value"] = normalize_added_cell_value(
                                cell_data.get("value", ""), column_types[name]
                            )
            except serializers.ValidationError as error:
                return self._gm.bad_request(error.detail)

            # A taken id is refused before billing or any write (mode=insert -> 409; mode=upsert -> update).
            if refusal := self._taken_row_id_refusal(dataset, rows, upsert):
                return refusal

            existing_ids = set()
            if upsert:
                existing_ids = {
                    str(row_id)
                    for row_id in Row._base_manager.filter(
                        id__in=[r["id"] for r in rows if r.get("id") is not None]
                    ).values_list("id", flat=True)
                }

            # Validate row limit
            organization = (
                getattr(request, "organization", None) or request.user.organization
            )
            existing_rows_count = Row.objects.filter(
                dataset=dataset, deleted=False
            ).count()
            new_rows_count = len(rows) - len(existing_ids)
            prospective_total = existing_rows_count + new_rows_count

            if log_and_deduct_cost_for_resource_request is not None:
                call_log_row = log_and_deduct_cost_for_resource_request(
                    organization,
                    api_call_type=APICallTypeChoices.ROW_ADD.value,
                    config={"total_rows": prospective_total},
                    workspace=request.workspace,
                )
                if (
                    call_log_row is None
                    or call_log_row.status == APICallStatusChoices.RESOURCE_LIMIT.value
                ):
                    return dataset_row_limit_reached_response(ROW_LIMIT_REACHED_MESSAGE)
                call_log_row.status = APICallStatusChoices.SUCCESS.value
                call_log_row.save()

            # Prepare and upload media before opening the transaction so a failed
            # cell upload is reported without saving empty cells or partial rows.
            prepared_rows = []
            upload_errors = {}
            uploaded = []
            for index, row_data in enumerate(rows):
                row_number = index + 1
                submitted = {
                    cell["column_name"]: cell for cell in row_data.get("cells", [])
                }
                row_key = str(row_data["id"]) if row_data.get("id") else None
                is_update = row_key in existing_ids
                prepared_cells = {}
                for column in columns:
                    if is_update and column.name not in submitted:
                        continue
                    try:
                        prepared_cells[column.name] = self._prepared_cell(
                            column,
                            submitted.get(column.name),
                            dataset_id,
                            uploaded=uploaded,
                        )
                    except _MediaUploadError as err:
                        upload_errors[f"Row {row_number}, {column.name}"] = [str(err)]
                prepared_rows.append((row_data, row_key, is_update, prepared_cells))

            if upload_errors:
                discard_stored(uploaded)
                return self._gm.bad_request(upload_errors)

            last_row = (
                Row.all_objects.filter(dataset=dataset).order_by("-order").first()
            )
            if last_row:
                max_order = last_row.order
            else:
                max_order = -1
            # A failed batch must not leave earlier rows behind for a retry.
            created = updated = 0
            try:
                with transaction.atomic():
                    for row_data, row_key, is_update, prepared_cells in prepared_rows:
                        if is_update:
                            # Same write path as a manual edit: the cell is saved
                            # through the row-activity manager, so history and the
                            # statement triggers record it. Only sent columns change.
                            row = Row.objects.get(id=row_key, dataset=dataset)
                            for column in columns:
                                if column.name not in prepared_cells:
                                    continue
                                value, infos, metadata = prepared_cells[column.name]
                                cell = Cell.objects.filter(
                                    row=row, column=column, deleted=False
                                ).first()
                                if cell is None:
                                    cell = Cell(
                                        id=uuid.uuid4(),
                                        dataset=dataset,
                                        column=column,
                                        row=row,
                                    )
                                cell.value = value
                                cell.value_infos = infos
                                cell.column_metadata = metadata
                                cell.status = CellStatus.PASS.value
                                cell.save()
                            updated += 1
                            continue

                        new_row = Row.objects.create(
                            id=row_data.get("id", str(uuid.uuid4())),
                            dataset=dataset,
                            order=max_order + 1 + created,
                        )
                        cells_to_create = []
                        for column in columns:
                            value, infos, metadata = prepared_cells[column.name]
                            cells_to_create.append(
                                Cell(
                                    id=uuid.uuid4(),
                                    dataset=dataset,
                                    column=column,
                                    row=new_row,
                                    value=value,
                                    value_infos=infos,
                                    column_metadata=metadata,
                                )
                            )
                        # Bulk create all cells for this row at once to maintain consistency
                        Cell.objects.bulk_create(cells_to_create)
                        created += 1
            except Exception:
                discard_stored(uploaded)
                raise

            if upsert:
                return Response(
                    {
                        "status": True,
                        "result": (
                            f"Successfully upserted {len(rows)} row(s): "
                            f"{created} created, {updated} updated"
                        ),
                        "created": created,
                        "updated": updated,
                    }
                )
            return self._gm.success_response(f"Successfully added {len(rows)} row(s)")

        except IntegrityError:
            # A concurrent request took one of the ids after the check above;
            # the atomic block has already rolled the whole batch back.
            if dataset is not None and (
                refusal := self._taken_row_id_refusal(dataset, rows, upsert)
            ):
                return refusal
            logger.exception("Integrity error in adding data to rows")
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_ADD_DATA_TO_ROWS")
            )
        except Exception as e:
            logger.exception(f"Error in adding data to rows: {str(e)}")
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_ADD_DATA_TO_ROWS")
            )


_ACTIVE_FILE_PROCESSING_STATUSES = frozenset({"queued", "processing", "creating_cells"})


def _is_active_file_import_status(dataset_config: Any) -> bool:
    """Return True while a background file import has not finished writing cells."""
    if not isinstance(dataset_config, dict):
        return False
    status_val = dataset_config.get("file_processing_status", "")
    return isinstance(status_val, str) and (
        status_val in _ACTIVE_FILE_PROCESSING_STATUSES
    )


def _serialize_cell_value(data_type: str, value: Any) -> Any:
    """Encode native dict/list values as JSON strings for json/array TextField cells."""
    if data_type in (
        DataTypeChoices.JSON.value,
        DataTypeChoices.ARRAY.value,
    ) and isinstance(value, (dict, list)):
        return json.dumps(value)
    return value


class DatasetDeleteSerializer(serializers.Serializer):
    dataset_ids = serializers.ListField(
        child=serializers.UUIDField(),
        required=True,
        allow_empty=False,
        max_length=50,
    )


DATASET_IN_USE_ERROR_CODE = "dataset_in_use"


def _dataset_delete_experiments_conflict_message(*, dataset_count, experiment_count):
    if experiment_count == 1:
        used_phrase = "1 experiment"
        delete_phrase = "Delete that experiment first"
    else:
        used_phrase = f"{experiment_count} experiments"
        delete_phrase = "Delete those experiments first"
    if dataset_count == 1:
        return (
            f"This dataset is used by {used_phrase}. "
            f"{delete_phrase}, then delete the dataset."
        )
    return (
        f"These datasets are used by {used_phrase}. "
        f"{delete_phrase}, then delete the datasets."
    )


class DeleteDatasetView(APIView):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    @validated_request(
        request_serializer=DatasetDeleteSerializer,
        responses={
            200: DevelopDatasetMessageResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
    )
    def delete(self, request, dataset_id=None, *args, **kwargs):
        try:
            with transaction.atomic():
                # Lock target datasets in deterministic order so a concurrent
                # experiment cannot commit between the usage check and delete.
                datasets = list(
                    Dataset.objects.select_for_update(of=("self",))
                    .filter(
                        id__in=request.validated_data["dataset_ids"],
                        deleted=False,
                        organization=getattr(request, "organization", None)
                        or request.user.organization,
                    )
                    .order_by("id")
                )

                # Check if all requested datasets were found
                found_ids = {str(d.id) for d in datasets}
                requested_ids = {str(d) for d in request.validated_data["dataset_ids"]}
                missing_ids = requested_ids - found_ids

                if missing_ids:
                    return self._gm.bad_request(
                        f"{get_error_message('DATASETS_NOT_FOUND')}: {', '.join(missing_ids)}"
                    )

                target_ids = [d.id for d in datasets]
                experiment_count = without_quick_tests(
                    ExperimentsTable.all_objects.filter(
                        Q(dataset_id__in=target_ids)
                        | Q(snapshot_dataset_id__in=target_ids),
                        deleted=False,
                    )
                ).count()
                if experiment_count > 0:
                    return Response(
                        build_error_envelope(
                            _dataset_delete_experiments_conflict_message(
                                dataset_count=len(target_ids),
                                experiment_count=experiment_count,
                            ),
                            status_code=status.HTTP_409_CONFLICT,
                            code=DATASET_IN_USE_ERROR_CODE,
                            details={"experiment_count": [str(experiment_count)]},
                        ),
                        status=status.HTTP_409_CONFLICT,
                    )

                # Bulk soft-delete datasets
                updated_count = Dataset.all_objects.filter(
                    id__in=target_ids,
                    deleted=False,
                ).update(deleted=True, deleted_at=timezone.now())

            return self._gm.success_response(
                f"{updated_count} datasets deleted successfully"
            )

        except Exception as e:
            logger.exception(f"Error in deleting the dataset: {str(e)}")
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_DELETE_DATASET")
            )


class UpdateColumnNameView(APIView):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]
    # parser_classes = (MultiPartParser, FormParser, JSONParser)

    @validated_request(
        request_serializer=DatasetUpdateColumnNameRequestSerializer,
        responses={
            200: DevelopDatasetMessageResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
    )
    def put(self, request, dataset_id, column_id, *args, **kwargs):
        try:
            if not _request_dataset_queryset(request).filter(id=dataset_id).exists():
                return self._gm.not_found("Dataset not found")
            if (
                not _request_column_queryset(request)
                .filter(dataset_id=dataset_id, id=column_id)
                .exists()
            ):
                return self._gm.not_found("Column not found")
            new_column_name = request.validated_data.get("new_column_name")

            if len(new_column_name) > 255:
                return self._gm.bad_request(get_error_message("COLUMN_NAME_TOO_LONG"))

            with transaction.atomic():
                # The scope check runs again under the locks, before any write.
                dataset, column = self._locked_dataset_and_column(
                    request, dataset_id, column_id
                )
                if dataset is None:
                    return self._gm.not_found("Dataset not found")
                if column is None:
                    return self._gm.not_found("Column not found")
                old_column_name = column.name

                if new_column_name != old_column_name:
                    if Column.objects.filter(
                        name=new_column_name,
                        dataset=dataset,
                        dataset__organization=getattr(request, "organization", None)
                        or request.user.organization,
                        deleted=False,
                    ).exists():
                        return self._gm.bad_request(
                            get_error_message("COLUMN_NAME_EXISTS")
                        )

                    column.name = new_column_name
                    column.save()

                # Re-run propagation even on an identical retry. Any failure
                # rolls back both the column and its derived references.
                if column.source == SourceChoices.RUN_PROMPT.value and column.source_id:
                    self._update_derived_variables_for_renamed_column(
                        dataset, column, old_column_name, new_column_name
                    )

            return self._gm.success_response("Column name updated successfully")

        except Http404:
            raise
        except Exception as e:
            logger.exception(f"Error in updating column name: {str(e)}")
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_UPDATE_COLUMN_NAME")
            )

    def _locked_dataset_and_column(self, request, dataset_id, column_id):
        """Lock the caller's dataset, then its run prompter, then the column.

        Both rows come from the request-scoped querysets, so a dataset
        or column outside the caller's organization and workspace is None and
        the caller answers it like an unknown id, never as a server error.
        Serialize renames without blocking Cell inserts' foreign-key checks:
        FOR NO KEY UPDATE on the scoped rows only, not on the nullable
        workspace joins from their managers.
        """
        dataset = (
            _request_dataset_queryset(request)
            .select_for_update(of=("self",), no_key=True)
            .filter(id=dataset_id)
            .first()
        )
        if dataset is None:
            return None, None
        column = (
            _request_column_queryset(request)
            .filter(id=column_id, dataset_id=dataset.id)
            .first()
        )
        if column is None:
            return dataset, None
        # Match run-prompt editing's prompter-before-column lock order.
        if column.source == SourceChoices.RUN_PROMPT.value and column.source_id:
            self._run_prompter_for_update(dataset, column)
        # Re-read after waiting, and refuse if the source changed before
        # its lock was acquired rather than locking a different prompter.
        column = (
            _request_column_queryset(request)
            .select_for_update(of=("self",), no_key=True)
            .filter(
                id=column_id,
                dataset_id=dataset.id,
                source=column.source,
                source_id=column.source_id,
            )
            .first()
        )
        return dataset, column

    def _run_prompter_for_update(self, dataset, column):
        return (
            RunPrompter.objects.select_for_update(of=("self",))
            .filter(
                Q(organization_id=dataset.organization_id)
                | Q(organization_id__isnull=True),
                id=column.source_id,
                dataset=dataset,
                deleted=False,
            )
            .first()
        )

    def _update_derived_variables_for_renamed_column(
        self, dataset, column, old_column_name: str, new_column_name: str
    ):
        """Update the run prompter's dataset-local derived references.

        Prompt versions are independent shared assets, not dataset metadata.
        Propagation errors reach the caller's logged error response.
        """
        run_prompter = self._run_prompter_for_update(dataset, column)

        if run_prompter:
            if rename_derived_variables_in_run_prompter(
                run_prompter, old_column_name, new_column_name
            ):
                run_prompter.save(update_fields=["run_prompt_config"])

        logger.info(
            "Updated derived variables for renamed column",
            old_name=old_column_name,
            new_name=new_column_name,
            column_id=str(column.id),
        )


class EditDatasetBehaviorView(APIView):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    @validated_request(
        responses={200: DatasetDetailsResponseSerializer, **MODEL_HUB_ERROR_RESPONSES},
    )
    def get(self, request, dataset_id, *args, **kwargs):
        dataset = _request_dataset_queryset(request).filter(id=dataset_id).first()
        if dataset is None:
            return self._gm.not_found("Dataset not found")
        return self._gm.success_response(
            {
                "id": str(dataset.id),
                "name": dataset.name,
                "description": dataset.description,
                "tags": dataset.tags,
                "metadata": dataset.metadata,
            }
        )

    @validated_request(
        request_serializer=DatasetSettingsRequestSerializer,
        responses={
            200: DevelopDatasetMessageResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
    )
    @transaction.atomic
    def put(self, request, dataset_id, *args, **kwargs):
        from model_hub.services.dataset_metadata import (
            DatasetMetadataError,
            merge_metadata,
        )

        try:
            # Get request parameters
            dataset_name = request.validated_data.get("dataset_name")
            column_order = request.validated_data.get("column_order", [])
            column_config = request.validated_data.get("column_config", {})
            dataset_config = request.validated_data.get("dataset_config", {})

            # Lock the scoped row before reading its metadata. Every settings
            # save takes this lock, including saves that omit metadata, so a
            # stale settings instance cannot overwrite another metadata patch.
            # Lock only Dataset, not the nullable workspace join in this scope.
            dataset = (
                _request_dataset_queryset(request)
                .select_for_update(of=("self",))
                .filter(id=dataset_id)
                .first()
            )
            if dataset is None:
                return self._gm.not_found("Dataset not found")

            if {"attach_agent_ids", "detach_agent_ids"} & set(request.validated_data):
                from model_hub.services.dataset_agents import (
                    AGENTS_MAX,
                    available_graphs,
                    merged_agent_ids,
                )
                from model_hub.utils.workspace_scope import request_workspace

                workspace = request_workspace(request)
                if not workspace or not request.user.can_write_to_workspace(workspace):
                    return self._gm.forbidden_response(
                        "Workspace write access required."
                    )
                attach = request.validated_data.get("attach_agent_ids", [])
                detach = request.validated_data.get("detach_agent_ids", [])
                # Validate the change before any other setting saves.
                found = set(
                    available_graphs(request)
                    .filter(id__in=attach)
                    .values_list("id", flat=True)
                )
                if found != set(attach):
                    return self._gm.not_found("Agent not found")
                # Merge against the locked row, never a client's stale list.
                agent_ids = merged_agent_ids(dataset, attach, detach)
                # Only agents this caller can see (and detach) count.
                visible = (
                    available_graphs(request).filter(id__in=agent_ids).count()
                    if agent_ids
                    else 0
                )
                if visible > AGENTS_MAX:
                    return self._gm.bad_request(
                        f"A dataset can be attached to up to {AGENTS_MAX} agents."
                    )
                dataset.dataset_config = {
                    **(dataset.dataset_config or {}),
                    "agent_ids": agent_ids,
                }

            # Validate before any persistent settings/default-eval writes. The
            # pure merge preserves types, deletes null-valued keys, and checks
            # the resulting key count while the row remains locked.
            if "metadata" in request.validated_data:
                try:
                    dataset.metadata = merge_metadata(
                        dataset.metadata, request.validated_data["metadata"]
                    )
                except DatasetMetadataError as exc:
                    return self._gm.bad_request(str(exc))

            # Merge, never replace: settings this request does not name (eval
            # recommendations, version labels, ...) are kept.
            if dataset_config:
                from model_hub.utils.workspace_scope import request_workspace

                workspace = dataset.workspace or request_workspace(request)
                if not workspace or not request.user.can_write_to_workspace(workspace):
                    return self._gm.forbidden_response(
                        "Workspace write access required."
                    )
                if "environment_labels" in dataset_config:
                    labels = list(
                        dict.fromkeys(
                            [
                                *(dataset.dataset_config or {}).get(
                                    "environment_labels", []
                                ),
                                *dataset_config["environment_labels"],
                            ]
                        )
                    )
                    if len(labels) > 100:
                        return self._gm.bad_request("At most 100 environments.")
                    dataset_config["environment_labels"] = labels
                dataset.dataset_config = {
                    **(dataset.dataset_config or {}),
                    **dataset_config,
                }

            # Update dataset name if provided
            if dataset_name:
                if dataset_name != dataset.name:
                    if Dataset.objects.filter(
                        name=dataset_name,
                        deleted=False,
                        organization=getattr(request, "organization", None)
                        or request.user.organization,
                    ).exists():
                        return self._gm.bad_request(
                            get_error_message("DATASET_NAME_EXISTS")
                        )
                    dataset.name = dataset_name

            # Get all valid column IDs for this dataset once (for both column_order and column_config validation)
            column_sources = {
                str(column_id): column_source
                for column_id, column_source in Column.objects.filter(
                    dataset=dataset, deleted=False
                ).values_list("id", "source")
            }
            valid_column_ids_str = set(column_sources)

            # Validate column_order if provided
            if column_order and len(column_order) > 0:
                column_order = [
                    str(column_id) if not isinstance(column_id, str) else column_id
                    for column_id in column_order
                ]
                invalid_columns = set(column_order) - valid_column_ids_str
                if invalid_columns:
                    return self._gm.bad_request(
                        f"{get_error_message('INVALID_COLUMN_IDS')}: {', '.join(invalid_columns)}"
                    )

                dataset.column_order = column_order

            # Validate and update column_config if provided
            if column_config:
                # Get existing config or initialize empty dict
                existing_config = dataset.column_config or {}

                # Validate all column IDs in column_config at once
                column_config_ids = set(column_config.keys())
                invalid_config_columns = column_config_ids - valid_column_ids_str
                if invalid_config_columns:
                    return self._gm.bad_request(
                        f"{get_error_message('INVALID_COLUMN_IDS')}: {', '.join(map(str, invalid_config_columns))}"
                    )

                role_columns = [
                    column_id
                    for column_id, config in column_config.items()
                    if config.get("role") not in (None, "none")
                    and column_sources.get(column_id) != SourceChoices.OTHERS.value
                ]
                if role_columns:
                    return self._gm.bad_request(
                        "Only data columns can take a role (input, expected, "
                        f"metadata): {', '.join(map(str, role_columns))}"
                    )

                for column_id, config in column_config.items():
                    # Update or create column configuration
                    column_settings = dict(existing_config.get(column_id) or {})

                    # Update visibility and frozen status if provided
                    column_settings["is_visible"] = config.get(
                        "is_visible", column_settings.get("is_visible", True)
                    )
                    column_settings["is_frozen"] = config.get(
                        "is_frozen", column_settings.get("is_frozen", None)
                    )
                    # A user column's role; "none" / null clears it.
                    if "role" in config:
                        if config["role"] in (None, "none"):
                            column_settings.pop("role", None)
                        else:
                            column_settings["role"] = config["role"]

                    existing_config[column_id] = column_settings

                dataset.column_config = existing_config

            # "Use in new experiments" (the whole set; [] clears it).
            default_ids = request.validated_data.get("experiment_default_eval_ids")
            if default_ids is not None:
                from model_hub.services import experiment_defaults

                try:
                    experiment_defaults.set_experiment_defaults(
                        dataset=dataset,
                        organization=_request_organization(request),
                        eval_ids=default_ids,
                    )
                except experiment_defaults.ExperimentDefaultsError as exc:
                    return self._gm.bad_request(str(exc))

            # Omitted details are preserved; explicit empty values clear them.
            for field in ("description", "tags"):
                if field in request.validated_data:
                    setattr(dataset, field, request.validated_data[field])

            # Deliberately opt into metadata writes only for a metadata patch.
            # Include updated_at to retain the normal settings-save timestamp.
            update_fields = [
                "name",
                "description",
                "tags",
                "column_order",
                "column_config",
                "dataset_config",
                "updated_at",
            ]
            if "metadata" in request.validated_data:
                update_fields.append("metadata")
            dataset.save(update_fields=update_fields)

            return self._gm.success_response("Dataset behavior updated successfully")

        except Http404:
            raise
        except Exception as e:
            # This handler returns a response instead of re-raising. Explicitly
            # roll back the atomic block, including earlier default-eval writes.
            transaction.set_rollback(True)
            logger.exception(f"Error in editing the dataset behavior: {str(e)}")
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_EDIT_DATASET_BEHAVIOR")
            )


@row_activity_requests
class UpdateCellValueView(APIView):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]
    # parser_classes = (MultiPartParser, FormParser, JSONParser)

    async def _handle_upload_file(self):
        pass

    def _convert_file_to_base64(self, request):
        file = request.FILES.get("new_value")

        if file:
            try:
                # Reset file pointer to beginning in case it was read before
                if hasattr(file, "seek"):
                    file.seek(0)

                # Add debugging information
                logger.info(
                    f"Processing file: {file.name}, size: {file.size}, content_type: {file.content_type}"
                )

                file_content = file.read()

                base64_content = base64.b64encode(file_content).decode("utf-8")

                mime_type = file.content_type
                base64_string_with_mime = f"data:{mime_type};base64,{base64_content}"

                # Validate the base64 string
                try:
                    # Test if we can decode it back
                    base64.b64decode(base64_content)
                except Exception as decode_error:
                    logger.error(f"Base64 validation failed: {str(decode_error)}")
                    raise ValueError(  # noqa: B904
                        f"Generated base64 string is invalid: {str(decode_error)}"
                    )

                return base64_string_with_mime
            except Exception as e:
                logger.error(f"Error converting file to base64: {str(e)}")
                raise ValueError(f"Failed to convert file to base64: {str(e)}") from e
        else:
            # If no file, check if new_value is already a base64 string in request.data
            new_value = request.data.get("new_value")
            if (
                new_value
                and isinstance(new_value, str)
                and new_value.startswith("data:")
            ):
                # It's already a base64 string with mime type
                return new_value
            elif (
                new_value
                and isinstance(new_value, str)
                and new_value.startswith("http")
            ):
                return new_value
            elif (
                new_value
                and isinstance(new_value, str)
                and new_value.startswith("data:application/")
            ):
                # It's already a base64 string with mime type (for documents)
                return new_value
            else:
                return None

    def _convert_to_base64(self, request):
        file = request.FILES.get("new_value")

        if file:
            audio_content = file.read()
            base64_audio = base64.b64encode(audio_content).decode("utf-8")

            mime_type = file.content_type

            base64_string_with_mime = f"data:{mime_type};base64,{base64_audio}"

            return base64_string_with_mime
        else:
            return None

    # fmt: off
    @validated_request(
        request_serializer=DatasetUpdateCellValueRequestSerializer,
        responses={
            200: DevelopDatasetMessageResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
    )
    def post(self, request, dataset_id, *args, **kwargs):
        try:
            payload = request.validated_data
            row_id = payload.get("row_id")
            column_id = payload.get("column_id")
            if not all([row_id, column_id]) or "new_value" not in payload:
                return self._gm.bad_request(
                    get_error_message("MISSING_ROW_ID_COLUMN_ID_AND_NEW_VALUE")
                )
            new_value = payload.get("new_value")
            # Authorize through the row's dataset, including legacy cells whose
            # redundant dataset FK is null. Never drop the requested dataset.
            scoped_rows = _request_row_queryset(request).filter(dataset_id=dataset_id)
            cell = Cell.objects.filter(
                Q(dataset_id=dataset_id) | Q(dataset__isnull=True),
                row_id=row_id,
                row_id__in=scoped_rows.values("id"),
                column_id=column_id,
                column__dataset_id=dataset_id,
                column__deleted=False,
                deleted=False,
            ).select_related("column").first()
            if cell is None:
                return self._gm.not_found("Cell not found")

            column = cell.column
            column_data_type = column.data_type

            # Check if column is editable (non-editable source types cannot be edited)
            from model_hub.services.dataset_validators import (
                MAX_CELL_VALUE_LENGTH,
                validate_column_is_editable,
            )

            is_editable, edit_err = validate_column_is_editable(column)
            if not is_editable:
                return self._gm.bad_request(edit_err)

            # Check max value length (skip for media types — their base64 data
            # is uploaded to S3, not stored in the cell)
            MEDIA_TYPES = {
                DataTypeChoices.IMAGE.value,
                DataTypeChoices.IMAGES.value,
                DataTypeChoices.AUDIO.value,
                DataTypeChoices.DOCUMENT.value,
            }
            if (
                isinstance(new_value, str)
                and len(new_value) > MAX_CELL_VALUE_LENGTH
                and column_data_type not in MEDIA_TYPES
            ):
                return self._gm.bad_request(
                    f"Value exceeds maximum length of {MAX_CELL_VALUE_LENGTH} characters"
                )

            # Handle absence without discarding numeric zero or boolean false.
            if is_empty_cell_value(new_value):
                cell.value = None
                cell.value_infos = json.dumps({})
                cell.status = CellStatus.PASS.value
                if column_data_type == DataTypeChoices.AUDIO.value:
                    cleared_metadata = dict(cell.column_metadata or {})
                    cleared_metadata.pop("audio_duration_seconds", None)
                    cell.column_metadata = cleared_metadata
            elif column_data_type == DataTypeChoices.TEXT.value:
                cell.value = str(new_value)
                cell.value_infos = json.dumps({})
                cell.status = CellStatus.PASS.value
            elif column_data_type == DataTypeChoices.BOOLEAN.value:
                if new_value is True or new_value in BooleanChoices.TRUE_OPTIONS.value:
                    cell.value = "true"
                    cell.value_infos = json.dumps({})
                    cell.status = CellStatus.PASS.value
                elif new_value is False or new_value in BooleanChoices.FALSE_OPTIONS.value:
                    cell.value = "false"
                    cell.value_infos = json.dumps({})
                    cell.status = CellStatus.PASS.value
                else:
                    # Return back an error
                    return self._gm.bad_request(
                        f"{get_error_message('INVALID_BOOLEAN_VALUE')}"
                        " \
                    {}".format(
                            BooleanChoices.TRUE_OPTIONS.value
                            + BooleanChoices.FALSE_OPTIONS.value
                        )
                    )
            elif column_data_type == DataTypeChoices.INTEGER.value:
                from model_hub.services.dataset_schema import integer_cell_text

                try:
                    cell.value = integer_cell_text(new_value)
                except serializers.ValidationError as error:
                    return self._gm.bad_request(str(error.detail[0]))
                cell.value_infos = json.dumps({})
                cell.status = CellStatus.PASS.value
            elif column_data_type == DataTypeChoices.FLOAT.value:
                # check if the value can be converted to a float
                try:
                    float(new_value)
                except (ValueError, TypeError):
                    return self._gm.bad_request(
                        get_error_message("INVALID_FLOAT_VALUE")
                    )
                cell.value = float(new_value)
                cell.value_infos = json.dumps({})
                cell.status = CellStatus.PASS.value
            elif column_data_type == DataTypeChoices.DATETIME.value:
                found_format = False
                for date_format in DateTimeFormatChoices.OPTIONS.value:
                    try:
                        dt = datetime.strptime(new_value, date_format)
                        # Convert to standard format
                        cell.value = dt.strftime("%Y-%m-%d %H:%M:%S")
                        cell.value_infos = json.dumps({})
                        cell.status = CellStatus.PASS.value
                        cell.save()
                        found_format = True
                        break
                    except ValueError:
                        continue
                if not found_format:
                    return self._gm.bad_request(
                        f"Invalid datetime value. \
                    The value must be in one of the following formats: \
                    {DateTimeFormatChoices.OPTIONS.value}"
                    )

            elif column_data_type == DataTypeChoices.ARRAY.value:
                # check if the value can be converted to a json
                try:
                    if new_value.strip().startswith("["):
                        json_value = json.loads(new_value)
                    else:
                        return self._gm.bad_request(get_error_message("INVALID_ARRAY"))
                except (ValueError, TypeError, json.JSONDecodeError):
                    return self._gm.bad_request(
                        get_error_message("INVALID_ARRAY_VALUE")
                    )
                cell.value = json.dumps(json_value)
                cell.value_infos = json.dumps({})
                cell.status = CellStatus.PASS.value

            elif column_data_type == DataTypeChoices.JSON.value:
                # check if the value can be converted to a json
                try:
                    if new_value.strip().startswith("{"):
                        json_value = json.loads(new_value)
                    else:
                        return self._gm.bad_request(
                            get_error_message("INVALID_JSON_FORMAT")
                        )
                except (ValueError, TypeError, json.JSONDecodeError):
                    return self._gm.bad_request(get_error_message("INVALID_JSON_VALUE"))
                cell.value = json.dumps(json_value)
                cell.value_infos = json.dumps({})
                cell.status = CellStatus.PASS.value

            elif column_data_type == DataTypeChoices.IMAGE.value:
                try:
                    if not isinstance(new_value, str):
                        new_value = self._convert_to_base64(request)

                    # Handle empty image value
                    if not new_value or (
                        isinstance(new_value, str) and new_value.strip() == ""
                    ):
                        if payload.get("new_value") != []:
                            return self._gm.bad_request("Invalid image value")
                        cell.value = None
                        cell.value_infos = json.dumps({})
                        cell.status = CellStatus.PASS.value
                    else:
                        image_url, _ = store_image(
                            new_value, dataset_id, upload=upload_image_to_s3
                        )
                        cell.value = image_url
                        cell.value_infos = json.dumps({})
                        cell.status = CellStatus.PASS.value

                except Exception as e:
                    logger.error(f"ERROR: {e}")
                    # A refused replacement must leave the saved cell intact.
                    # The https:// transport refusal is meant for the user
                    # here; every other failure stays generic.
                    return self._gm.bad_request(
                        https_refusal_message(e) or "Invalid image value"
                    )

            elif column_data_type == DataTypeChoices.AUDIO.value:
                try:
                    if not isinstance(new_value, str):
                        logger.info("Got AUDIO FILE")
                        new_value = self._convert_to_base64(request)
                    logger.info("GOT AUDIO BASE64")

                    # Handle empty audio value
                    if not new_value or (
                        isinstance(new_value, str) and new_value.strip() == ""
                    ):
                        cell.value = None
                        cell.value_infos = json.dumps({})
                        cell.status = CellStatus.PASS.value
                        cleared_metadata = dict(cell.column_metadata or {})
                        cleared_metadata.pop("audio_duration_seconds", None)
                        cell.column_metadata = cleared_metadata
                    else:
                        existing_metadata = dict(cell.column_metadata or {})
                        uploaded_durations = []

                        def upload_keeping_duration(*args, **kwargs):
                            # store_audio returns only the URL; keep the
                            # measured duration for column_metadata.
                            url, seconds = upload_audio_to_s3_duration(
                                *args, **kwargs
                            )
                            uploaded_durations.append(seconds)
                            return url, seconds

                        audio_url, value_infos = store_audio(
                            new_value,
                            dataset_id,
                            # Reuse the stored duration only for the same file.
                            (
                                existing_metadata.get("audio_duration_seconds")
                                if new_value == cell.value
                                else None
                            ),
                            cell.value_infos,
                            upload=upload_keeping_duration,
                        )
                        cell.value_infos = json.dumps(value_infos)
                        cell.status = CellStatus.PASS.value
                        cell.value = audio_url
                        duration = (
                            uploaded_durations[-1] if uploaded_durations else None
                        )
                        if duration:
                            existing_metadata["audio_duration_seconds"] = float(
                                duration
                            )
                        else:
                            existing_metadata.pop("audio_duration_seconds", None)
                        cell.column_metadata = existing_metadata

                except Exception:
                    logger.exception("cell_audio_update_failed")
                    # A refused replacement must leave the saved cell intact.
                    return self._gm.bad_request("Failed to update audio cell.")

            elif column_data_type == DataTypeChoices.DOCUMENT.value:
                try:
                    logger.info("Got DOCUMENT FILE")
                    name = new_value
                    new_value = self._convert_file_to_base64(request)
                    logger.info("GOT DOCUMENT BASE64")

                    # Handle empty document value
                    if not new_value or (
                        isinstance(new_value, str) and new_value.strip() == ""
                    ):
                        if payload.get("new_value") != []:
                            return self._gm.bad_request("Invalid document value")
                        cell.value = None
                        cell.value_infos = json.dumps({})
                        cell.status = CellStatus.PASS.value
                    else:
                        doc_url, value_infos = store_document(
                            new_value,
                            dataset_id,
                            name,
                            cell.value_infos,
                            upload=upload_document_to_s3,
                        )
                        cell.value_infos = json.dumps(value_infos)
                        cell.status = CellStatus.PASS.value
                        cell.value = doc_url

                except Exception:
                    logger.exception("cell_document_update_failed")
                    # A refused replacement must leave the saved cell intact.
                    return self._gm.bad_request("Failed to update document cell.")

            elif column_data_type == DataTypeChoices.IMAGES.value:
                try:
                    # Handle empty images value
                    if not new_value or (
                        isinstance(new_value, str) and new_value.strip() == ""
                    ):
                        if payload.get("new_value") != []:
                            return self._gm.bad_request("Invalid images value")
                        cell.value = None
                        cell.value_infos = json.dumps({})
                        cell.status = CellStatus.PASS.value
                    else:
                        # Parse the incoming value - could be JSON array of URLs/base64
                        if isinstance(new_value, str):
                            try:
                                images_list = json.loads(new_value)
                            except json.JSONDecodeError:
                                # Single image as string
                                images_list = [new_value]
                        elif isinstance(new_value, list):
                            images_list = new_value
                        else:
                            images_list = [str(new_value)]

                        # Upload each image to S3
                        uploaded_urls = []
                        for img_value in images_list:
                            if img_value:
                                image_key = f"images/{dataset_id}/{uuid.uuid4()}"
                                image_url = upload_image_to_s3(
                                    img_value,
                                    bucket_name="fi-customer-data-dev",
                                    object_key=image_key,
                                )
                                uploaded_urls.append(image_url)

                        if not uploaded_urls and images_list != []:
                            return self._gm.bad_request("Invalid images value")

                        # Store as JSON array
                        cell.value = json.dumps(uploaded_urls)
                        cell.value_infos = json.dumps({})
                        cell.status = CellStatus.PASS.value

                except Exception as e:
                    logger.error(f"ERROR uploading images: {e}")
                    # A refused replacement must leave the saved cell intact.
                    # Same as the single-image branch above.
                    return self._gm.bad_request(
                        https_refusal_message(e) or "Invalid images value"
                    )

            else:
                cell.value = str(new_value)
                cell.value_infos = json.dumps({})
                cell.status = CellStatus.PASS.value

            cell.save()
            # insert_embeddings_task.delay(cell_id=cell.id)
            return self._gm.success_response("Cell value updated successfully")

        except Http404:
            raise
        except Exception as e:
            logger.exception(f"Error in updating the cell value: {str(e)}")
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_UPDATE_CELL_VALUE")
            )

    # fmt: on


@row_activity_requests
class UpdateRowView(APIView):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    def put(self, request, dataset_id, *args, **kwargs):
        try:
            rows = request.data.get("rows", [])
            if not rows:
                return self._gm.bad_request(get_error_message("DATA_MISSING"))

            dataset = _request_dataset_queryset(request).filter(id=dataset_id).first()
            if dataset is None:
                return self._gm.not_found(get_error_message("DATASET_NOT_FOUND"))

            # Get valid columns for this dataset
            columns = Column.objects.filter(dataset=dataset, deleted=False).exclude(
                source__in=[
                    SourceChoices.EXPERIMENT.value,
                    SourceChoices.EXPERIMENT_EVALUATION.value,
                    SourceChoices.EXPERIMENT_EVALUATION_TAGS.value,
                ]
            )

            # Update rows and cells
            for row_data in rows:
                row_id = row_data.get("id")
                if not row_id:
                    return self._gm.bad_request(get_error_message("ROW_ID_MISSING"))

                # Get existing row
                try:
                    row = Row.objects.get(id=row_id, dataset=dataset, deleted=False)
                except Row.DoesNotExist:
                    return self._gm.bad_request(get_error_message("ROW_NOT_FOUND"))

                provided_columns = {
                    cell["column_name"] for cell in row_data.get("cells", [])
                }

                # Update cells for this row
                for column in columns:
                    cell_value = ""
                    if column.name in provided_columns:
                        cell_data = next(
                            cell
                            for cell in row_data["cells"]
                            if cell["column_name"] == column.name
                        )
                        cell_value = cell_data.get("value", "")

                    # Update or create cell
                    Cell.objects.update_or_create(
                        dataset=dataset,
                        column=column,
                        row=row,
                        defaults={"value": cell_value},
                    )

            return self._gm.success_response(f"Successfully updated {len(rows)} row(s)")

        except Exception as e:
            logger.exception(f"Error in updating rows: {str(e)}")
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_UPDATE_ROW")
            )


@row_activity_requests
class UpdateColumnTypeView(APIView):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    @validated_request(
        request_serializer=DatasetUpdateColumnTypeRequestSerializer,
        responses={
            200: ColumnTypeConversionResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
    )
    def put(self, request, dataset_id, column_id, *args, **kwargs):
        try:
            new_data_type = request.validated_data.get("new_column_type")
            preview = request.validated_data.get("preview", True)
            force_update = request.validated_data.get("force_update", False)

            # Get dataset and column
            dataset = _request_dataset_or_legacy_owner(request, dataset_id)
            if dataset is None:
                return self._gm.not_found("Dataset not found")
            column = get_object_or_404(Column, id=column_id, dataset=dataset)

            # Validate data type
            if column.source_id:
                return self._gm.bad_request(
                    get_error_message("INVALID_COLUMN_TYPE_CHANGE")
                )
            if new_data_type not in [choice.value for choice in DataTypeChoices]:
                return self._gm.bad_request(get_error_message("INVALID_DATA_TYPE"))

            # If preview mode, run validation synchronously
            if preview:
                return self._validate_conversion(column, new_data_type, force_update)

            # Update column status to running
            column.data_type = new_data_type
            column.status = StatusType.RUNNING.value
            Cell.objects.filter(
                column=column, deleted=False, row__deleted=False
            ).update(status=CellStatus.RUNNING.value, value_infos=json.dumps({}))
            column.save()

            force_update = True

            # Start async conversion. If local Temporal is unavailable, run
            # the same conversion function inline so the API does not leave a
            # partially-mutated Running column behind after returning 500.
            response_status = StatusType.RUNNING.value
            response_message = "Column type conversion started"
            try:
                perform_conversion.apply_async(args=(column.id, new_data_type))
            except Exception:
                logger.exception(
                    "Column type conversion dispatch failed; running synchronously"
                )
                conversion_sync = getattr(
                    perform_conversion, "_original_func", perform_conversion
                )
                conversion_sync(column.id, new_data_type)
                response_status = StatusType.COMPLETED.value
                response_message = "Column type conversion completed"

            return self._gm.success_response(
                {
                    "message": response_message,
                    "column_id": str(column_id),
                    "new_data_type": new_data_type,
                    "status": response_status,
                }
            )

        except Exception as e:
            logger.exception(f"Error in updating column type: {str(e)}")
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_UPDATE_COLUMN_TYPE")
            )

    def _validate_conversion(self, column, new_data_type, force_update):
        """Validate the conversion without making changes"""
        try:
            cells = Cell.objects.filter(column=column, deleted=False)
            validation_result = self._get_validation_result(cells, new_data_type)

            if validation_result.get("invalid_count", 0) > 0 and not force_update:
                return self._gm.bad_request(validation_result)

            return self._gm.success_response(validation_result)

        except Exception as e:
            logger.exception(f"Invalid conversion: {str(e)}")
            return self._gm.internal_server_error_response("Invalid_conversion")

    def _get_validation_result(self, cells, new_data_type):
        """Validate the conversion and return preview results"""
        try:
            validation_result = {
                "invalid_count": 0,
                "invalid_values": [],
                "valid_conversion_samples": {},
                "new_data_type": new_data_type,
            }

            if new_data_type == DataTypeChoices.TEXT.value:
                # All values are valid as text
                validation_result["valid_conversion_samples"] = {
                    cell.value: cell.value for cell in cells[:5]
                }

            elif new_data_type == DataTypeChoices.BOOLEAN.value:
                regex_pattern = r"^(true|True|TRUE|1|yes|Yes|YES|Passed|Passed|PASSED|false|False|FALSE|0|no|No|NO|Failed|Failed|FAILED)$"
                valid_cells = cells.filter(value__iregex=regex_pattern).all()[:100]
                invalid_cells = cells.exclude(value__iregex=regex_pattern).all()

                validation_result["valid_conversion_samples"] = {
                    cell.value: (
                        BooleanChoices.TRUE.value
                        if cell.value.lower() in BooleanChoices.TRUE_OPTIONS.value
                        else BooleanChoices.FALSE.value
                    )
                    for cell in valid_cells
                }
                validation_result["invalid_count"] = cells.exclude(
                    value__iregex=regex_pattern
                ).count()
                validation_result["invalid_values"] = [
                    cell.value for cell in invalid_cells[:100]
                ]

            elif new_data_type == DataTypeChoices.INTEGER.value:
                regex_pattern = r"^\-?\d*\.?\d+$"
                valid_cells = cells.filter(value__regex=regex_pattern).all()[:100]
                invalid_cells = cells.exclude(value__regex=regex_pattern).all()

                validation_result["valid_conversion_samples"] = {
                    cell.value: int(float(cell.value)) for cell in valid_cells
                }
                validation_result["invalid_count"] = cells.exclude(
                    value__regex=regex_pattern
                ).count()
                validation_result["invalid_values"] = [
                    cell.value for cell in invalid_cells[:100]
                ]

            elif new_data_type == DataTypeChoices.FLOAT.value:
                regex_pattern = r"^\-?\d*\.?\d+$"
                valid_cells = cells.filter(value__regex=regex_pattern).all()[:100]
                invalid_cells = cells.exclude(value__regex=regex_pattern).all()

                validation_result["valid_conversion_samples"] = {
                    cell.value: float(cell.value) for cell in valid_cells
                }
                validation_result["invalid_count"] = cells.exclude(
                    value__regex=regex_pattern
                ).count()
                validation_result["invalid_values"] = [
                    cell.value for cell in invalid_cells[:100]
                ]

            elif new_data_type == DataTypeChoices.DATETIME.value:
                valid_conversion_samples = {}
                invalid_values = []
                invalid_count = 0

                for cell in cells[:100]:  # Check first 100 cells for preview
                    if not cell.value:
                        continue

                    found_format = False
                    for date_format in DateTimeFormatChoices.OPTIONS.value:
                        try:
                            dt = datetime.strptime(cell.value, date_format)
                            valid_conversion_samples[cell.value] = dt.strftime(
                                "%Y-%m-%d %H:%M:%S"
                            )
                            found_format = True
                            break
                        except ValueError:
                            continue

                    if not found_format:
                        invalid_count += 1
                        invalid_values.append(cell.value)

                validation_result["valid_conversion_samples"] = valid_conversion_samples
                validation_result["invalid_count"] = invalid_count
                validation_result["invalid_values"] = invalid_values

            elif new_data_type == DataTypeChoices.ARRAY.value:
                valid_conversion_samples = {}
                invalid_values = []
                invalid_count = 0

                for cell in cells[:100]:  # Check first 100 cells for preview
                    try:
                        if cell.value and cell.value.strip().startswith("["):
                            json_value = json.loads(cell.value)
                            valid_conversion_samples[cell.value] = json.dumps(
                                json_value
                            )
                        else:
                            invalid_count += 1
                            invalid_values.append(cell.value)
                    except json.JSONDecodeError:
                        invalid_count += 1
                        invalid_values.append(cell.value)

                validation_result["valid_conversion_samples"] = valid_conversion_samples
                validation_result["invalid_count"] = invalid_count
                validation_result["invalid_values"] = invalid_values

            elif new_data_type == DataTypeChoices.JSON.value:
                valid_conversion_samples = {}
                invalid_values = []
                invalid_count = 0

                for cell in cells[:100]:  # Check first 100 cells for preview
                    try:
                        if cell.value and cell.value.strip().startswith("{"):
                            json_value = json.loads(cell.value)
                            valid_conversion_samples[cell.value] = json.dumps(
                                json_value
                            )
                        else:
                            invalid_count += 1
                            invalid_values.append(cell.value)
                    except json.JSONDecodeError:
                        invalid_count += 1
                        invalid_values.append(cell.value)

                validation_result["valid_conversion_samples"] = valid_conversion_samples
                validation_result["invalid_count"] = invalid_count
                validation_result["invalid_values"] = invalid_values

            elif new_data_type == DataTypeChoices.IMAGE.value:
                # For images, we can only validate URL format or base64 encoding
                valid_conversion_samples = {}
                invalid_values = []
                invalid_count = 0

                url_pattern = r"^(http|https)://"
                base64_pattern = r"^data:image\/[a-zA-Z]+;base64,"

                for cell in cells[:100]:  # Check first 100 cells for preview
                    if cell.value and (
                        re.match(url_pattern, cell.value)
                        or re.match(base64_pattern, cell.value)
                    ):
                        valid_conversion_samples[cell.value] = "Valid image URL/base64"
                    else:
                        invalid_count += 1
                        invalid_values.append(cell.value)

                validation_result["valid_conversion_samples"] = valid_conversion_samples
                validation_result["invalid_count"] = invalid_count
                validation_result["invalid_values"] = invalid_values

            elif new_data_type == DataTypeChoices.IMAGES.value:
                # For multiple images, validate JSON array of URLs or base64 strings
                valid_conversion_samples = {}
                invalid_values = []
                invalid_count = 0

                url_pattern = r"^(http|https)://"
                base64_pattern = r"^data:image\/[a-zA-Z]+;base64,"

                for cell in cells[:100]:  # Check first 100 cells for preview
                    if not cell.value or cell.value.strip() == "":
                        continue

                    try:
                        # Try to parse as JSON array
                        images_list = json.loads(cell.value)
                        if isinstance(images_list, list):
                            # Validate each image in the array
                            all_valid = True
                            for img in images_list:
                                if img and not (
                                    re.match(url_pattern, str(img))
                                    or re.match(base64_pattern, str(img))
                                ):
                                    all_valid = False
                                    break
                            if all_valid:
                                valid_conversion_samples[cell.value] = (
                                    "Valid images array"
                                )
                            else:
                                invalid_count += 1
                                invalid_values.append(cell.value)
                        else:
                            # Single value - check if it's a valid image
                            if re.match(url_pattern, str(cell.value)) or re.match(
                                base64_pattern, str(cell.value)
                            ):
                                valid_conversion_samples[cell.value] = (
                                    "Valid single image"
                                )
                            else:
                                invalid_count += 1
                                invalid_values.append(cell.value)
                    except json.JSONDecodeError:
                        # Not JSON - check if it's a single valid image URL/base64
                        if re.match(url_pattern, str(cell.value)) or re.match(
                            base64_pattern, str(cell.value)
                        ):
                            valid_conversion_samples[cell.value] = "Valid single image"
                        else:
                            invalid_count += 1
                            invalid_values.append(cell.value)

                validation_result["valid_conversion_samples"] = valid_conversion_samples
                validation_result["invalid_count"] = invalid_count
                validation_result["invalid_values"] = invalid_values

            if validation_result["invalid_count"] > 0:
                validation_result["message"] = (
                    f"Found {validation_result['invalid_count']} invalid entries. "
                    "Please correct these entries or use force_update to proceed."
                )

            return validation_result

        except Exception as e:
            raise ValueError(f"Validation failed: {str(e)}")  # noqa: B904


@temporal_activity(time_limit=3600, queue="tasks_s")
def perform_conversion(column_id, new_data_type):
    """
    Perform datatype conversion with all-or-nothing guarantee.
    Either all cells convert successfully, or none are modified.
    """
    column = None
    try:
        column = get_object_or_404(Column, id=column_id)
        dataset = column.dataset
        dataset_config = dataset.dataset_config

        if dataset_config.get("dataset_source_local"):
            dataset_config.pop("dataset_source_local")
            dataset.dataset_config = dataset_config
            dataset.save()

        cells = Cell.objects.filter(column=column, deleted=False, row__deleted=False)

        # Convert cells - in lenient mode, failed cells keep their original values
        # In strict mode, any failure aborts the entire operation
        converter = DatatypeConverter(
            new_data_type,
            column.dataset_id,
            allow_partial_failure=True,  # Keep original values for failed cells
        )
        converter.convert(cells)

        # Only reached if conversion succeeded
        column.data_type = new_data_type
        column.status = StatusType.COMPLETED.value
        column.error_message = None
        column.save()

    except Exception as e:
        logger.exception(
            f"Error in perform_conversion for column {column_id}: {str(e)}"
        )
        # No data was modified - cells are still in original state
        if column:
            column.status = StatusType.FAILED.value
            column.error_message = str(e)
            column.save()
        raise  # Re-raise so Temporal knows the activity failed


class DatatypeConverter:
    """
    Handles datatype conversions with validation-first approach.
    Only updates DB if ALL conversions succeed.
    """

    def __init__(self, new_data_type, dataset_id=None, allow_partial_failure=False):
        self.new_data_type = new_data_type
        self.dataset_id = dataset_id
        self.allow_partial_failure = allow_partial_failure

    def convert(self, cells_queryset):
        """
        Convert cells with validation-first approach.

        In strict mode: Only updates DB if ALL conversions succeed.
        In lenient mode: Updates successful conversions, preserves original values for failures.
        """
        # Phase 1: Load all cells and attempt conversion in memory
        conversion_results = []
        cells_dict = {}  # Store cell objects by ID for reuse

        for cell in cells_queryset.iterator(chunk_size=1000):
            # Store cell object for later use
            cells_dict[str(cell.id)] = cell

            result = self._convert_single_cell(cell)
            conversion_results.append(result)

        # Phase 2: Check if any conversions failed
        failed_conversions = [r for r in conversion_results if not r.success]

        if failed_conversions:
            if not self.allow_partial_failure:
                # Strict mode - abort if ANY cell fails
                error_summary = self._generate_error_summary(failed_conversions)
                raise ValueError(
                    f"Conversion failed for {len(failed_conversions)} cells. "
                    f"No data was modified. {error_summary}"
                )
            else:
                # Lenient mode - restore original values for failed cells
                logger.warning(
                    f"Conversion failed for {len(failed_conversions)} cells. "
                    f"Keeping original values for failed cells."
                )
                for result in conversion_results:
                    if not result.success:
                        # Restore original value from cells_dict
                        original_cell = cells_dict[result.cell_id]
                        result.new_value = original_cell.value
                        result.status = CellStatus.ERROR.value
                        # Keep the error info but preserve the value

        # Phase 3: Apply conversions (pass cells_dict to avoid re-querying)
        self._apply_conversions(conversion_results, cells_dict)

    def _convert_single_cell(self, cell) -> ConversionResult:
        """Convert a single cell value without touching the database"""
        try:
            converter_map = {
                DataTypeChoices.TEXT.value: self._convert_cell_to_text,
                DataTypeChoices.BOOLEAN.value: self._convert_cell_to_boolean,
                DataTypeChoices.INTEGER.value: self._convert_cell_to_integer,
                DataTypeChoices.FLOAT.value: self._convert_cell_to_float,
                DataTypeChoices.DATETIME.value: self._convert_cell_to_datetime,
                DataTypeChoices.ARRAY.value: self._convert_cell_to_array,
                DataTypeChoices.JSON.value: self._convert_cell_to_json,
                DataTypeChoices.IMAGE.value: self._convert_cell_to_image,
                DataTypeChoices.IMAGES.value: self._convert_cell_to_images,
                DataTypeChoices.AUDIO.value: self._convert_cell_to_audio,
                DataTypeChoices.DOCUMENT.value: self._convert_cell_to_document,
            }

            converter = converter_map.get(self.new_data_type)
            if not converter:
                raise ValueError(f"Unsupported datatype: {self.new_data_type}")

            new_value, value_infos = converter(cell)

            return ConversionResult(
                cell_id=str(cell.id),
                success=True,
                new_value=new_value,
                status=CellStatus.PASS.value,
                value_infos=value_infos or {},
            )

        except Exception as e:
            return ConversionResult(
                cell_id=str(cell.id),
                success=False,
                new_value=None,
                status=CellStatus.ERROR.value,
                value_infos={"reason": str(e)},
                error_message=str(e),
            )

    def _apply_conversions(
        self, conversion_results: list[ConversionResult], cells_dict: dict
    ):
        """Apply all successful conversions using bulk update"""
        cells_to_update = []
        for result in conversion_results:
            cell = cells_dict.get(result.cell_id)
            if cell:
                cell.value = result.new_value
                cell.status = result.status
                cell.value_infos = json.dumps(result.value_infos)
                cells_to_update.append(cell)

        # Single bulk update - all cells updated together
        if cells_to_update:
            Cell.objects.bulk_update(
                cells_to_update, ["value", "status", "value_infos"], batch_size=1000
            )

    def _generate_error_summary(
        self, failed_conversions: list[ConversionResult]
    ) -> str:
        """Generate human-readable error summary"""
        if not failed_conversions:
            return ""

        # Show first 5 errors as examples
        sample_errors = failed_conversions[:5]
        error_details = "\n".join(
            [f"  - Cell {r.cell_id}: {r.error_message}" for r in sample_errors]
        )

        summary = f"\nFirst {len(sample_errors)} errors:\n{error_details}"
        if len(failed_conversions) > 5:
            summary += f"\n  ... and {len(failed_conversions) - 5} more"

        return summary

    # Individual converter methods - pure functions, no DB access

    def _is_default_empty_value(self, value, data_type=None):
        """
        Check if a value is a default empty value from ANY data type.

        Default empty values by type:
        - TEXT: "" or None
        - ARRAY: "[]"
        - JSON: "{}"
        - IMAGE/AUDIO/DOCUMENT: None or ""
        - INTEGER/FLOAT/DATETIME/BOOLEAN: None or ""

        Note: "false" for BOOLEAN is NOT a default empty value - it's actual data.

        This function checks if the value is a default empty value from ANY type,
        not just the target type. This allows conversions like {} -> [] or [] -> {}
        to work properly.
        """
        if value is None or value == "":
            return True

        # Convert to string and strip to handle both string and object representations
        str_value = str(value).strip()

        # Check if it's a default empty value from any type
        if str_value in ("{}", "[]"):
            return True

        return False

    def _convert_cell_to_text(self, cell):
        """Convert to text - always succeeds"""
        return cell.value, {}

    def _convert_cell_to_boolean(self, cell):
        """Convert to boolean"""
        # Empty cells will be false by default
        if self._is_default_empty_value(cell.value, self.new_data_type):
            return BooleanChoices.FALSE.value, {}

        try:
            true_pattern = r"^(true|1|yes|passed)$"
            false_pattern = r"^(false|0|no|failed)$"

            value_str = str(cell.value).strip()

            if re.match(true_pattern, value_str, re.IGNORECASE):
                return BooleanChoices.TRUE.value, {}
            elif re.match(false_pattern, value_str, re.IGNORECASE):
                return BooleanChoices.FALSE.value, {}
            else:
                # Default to false for non-matching values
                return BooleanChoices.FALSE.value, {"note": "Defaulted to false"}
        except Exception:
            # If regex fails, default to false
            return BooleanChoices.FALSE.value, {
                "note": "Defaulted to false due to conversion error"
            }

    def _convert_cell_to_integer(self, cell):
        """Convert to integer"""
        # Check for empty or default empty values (but not "false" - that's real data)
        if self._is_default_empty_value(cell.value, self.new_data_type):
            raise ValueError("Empty value cannot be converted to integer")

        try:
            int_value = int(float(str(cell.value).strip()))
            return str(int_value), {}
        except (ValueError, TypeError) as e:
            raise ValueError(f"Cannot convert '{cell.value}' to integer") from e

    def _convert_cell_to_float(self, cell):
        """Convert to float"""
        # Check for empty or default empty values (but not "false" - that's real data)
        if self._is_default_empty_value(cell.value, self.new_data_type):
            raise ValueError("Empty value cannot be converted to float")

        try:
            float_value = float(str(cell.value).strip())
            # Use Python's general format to avoid unnecessary decimals
            formatted = f"{float_value:g}"
            return formatted, {}
        except (ValueError, TypeError) as e:
            raise ValueError(f"Cannot convert '{cell.value}' to float") from e

    def _convert_cell_to_datetime(self, cell):
        """Convert to datetime"""
        # Check for empty or default empty values
        if self._is_default_empty_value(cell.value, self.new_data_type):
            raise ValueError("Empty value cannot be converted to datetime")

        cell_value = str(cell.value).strip()

        # Try standard datetime formats
        for date_format in DateTimeFormatChoices.OPTIONS.value:
            try:
                dt = datetime.strptime(cell_value, date_format)
                return dt.strftime("%Y-%m-%d %H:%M:%S"), {}
            except ValueError:
                continue

        # Try Unix timestamps
        if cell_value.isdigit():
            try:
                timestamp = float(cell_value)
                if len(cell_value) == 10:  # Seconds
                    dt = datetime.fromtimestamp(timestamp)
                elif len(cell_value) == 13:  # Milliseconds
                    dt = datetime.fromtimestamp(timestamp / 1000)
                else:
                    raise ValueError("Invalid timestamp length")
                return dt.strftime("%Y-%m-%d %H:%M:%S"), {}
            except (ValueError, OverflowError, OSError):
                pass

        raise ValueError(f"Cannot parse datetime from '{cell.value}'")

    def _convert_cell_to_array(self, cell):
        """Convert to array (JSON array)"""
        # if empty cell or default empty value (like "{}"), return default empty array
        if self._is_default_empty_value(cell.value):
            return "[]", {}

        try:
            cell_value = str(cell.value).strip()

            if not cell_value.startswith("["):
                raise ValueError(f"Value does not look like an array: '{cell.value}'")

            # Try parsing as JSON
            try:
                json_value = json.loads(cell_value)
                if not isinstance(json_value, list):
                    raise ValueError("Parsed value is not an array")
                return json.dumps(json_value), {}
            except json.JSONDecodeError as e:
                raise ValueError(f"Invalid array format: {str(e)}") from e

        except Exception as e:
            # Catch any other unexpected errors
            raise ValueError(f"Failed to convert to array: {str(e)}") from e

    def _convert_cell_to_json(self, cell):
        """Convert to JSON (JSON object)"""
        # if empty cell or default empty value (like "[]"), return default empty object
        if self._is_default_empty_value(cell.value):
            return "{}", {}

        try:
            cell_value = str(cell.value).strip()

            # Try direct JSON parsing
            try:
                json_value = json.loads(cell_value)

                # array is still fine to view as json.
                # if isinstance(json_value, list):
                #     raise ValueError("Value is an array, not a JSON object")
                return json.dumps(json_value), {}
            except json.JSONDecodeError:
                try:
                    json_value = json_repair.loads(cell_value)
                    return json.dumps(json_value), {}
                except json.JSONDecodeError:
                    # Try ast.literal_eval for Python dicts
                    try:
                        parsed = ast.literal_eval(cell_value)
                        if isinstance(parsed, dict):
                            return json.dumps(parsed), {}
                    except (ValueError, SyntaxError):
                        pass

            raise ValueError(f"Cannot parse as valid JSON: '{cell.value[:100]}...'")

        except ValueError:
            # Re-raise ValueError as-is (our custom error messages)
            raise
        except Exception as e:
            # Catch any other unexpected errors
            raise ValueError(f"Failed to convert to JSON: {str(e)}") from e

    _OWN_S3_BUCKETS = tuple(
        m.strip()
        for m in os.getenv(
            "OWN_S3_BUCKETS",
            "fi-customer-data,fi-customer-data-dev,fi-content,fi-content-dev",
        ).split(",")
        if m.strip()
    )

    @classmethod
    def _is_own_s3_url(cls, value):
        return any(is_own_storage_url(value, bucket) for bucket in cls._OWN_S3_BUCKETS)

    def _convert_cell_to_image(self, cell):
        """Convert to image - uploads to S3"""
        if self._is_default_empty_value(cell.value, self.new_data_type):
            return None, {}

        try:
            image_value = cell.value

            # Handle JSON array with single element (e.g., from images -> image conversion)
            if isinstance(image_value, str) and image_value.strip().startswith("["):
                try:
                    parsed = json.loads(image_value)
                    if isinstance(parsed, list) and len(parsed) == 1:
                        image_value = parsed[0]
                except (json.JSONDecodeError, TypeError):
                    pass

            # Our own stored objects are linked as-is: re-validating them is
            # redundant, and the HEAD would be SSRF-blocked outright on
            # MinIO/private storage endpoints. External URLs are validated.
            if self._is_own_s3_url(str(image_value)):
                return image_value, {}

            validate_file_url(str(image_value), "image")

            image_key = f"images/{self.dataset_id}/{uuid.uuid4()}"
            image_url = upload_image_to_s3(
                image_value, bucket_name="fi-customer-data-dev", object_key=image_key
            )
            return image_url, {}
        except Exception as e:
            raise ValueError(f"Failed to upload image: {str(e)}") from e

    def _convert_cell_to_images(self, cell):
        """Convert to images (multiple) - uploads each image to S3 and stores as JSON array"""
        if self._is_default_empty_value(cell.value, self.new_data_type):
            return None, {}

        try:
            # Parse the value - could be JSON array or single image
            if isinstance(cell.value, str):
                try:
                    images_list = json.loads(cell.value)
                    if not isinstance(images_list, list):
                        images_list = [images_list]
                except json.JSONDecodeError:
                    # Single image as string
                    images_list = [cell.value]
            elif isinstance(cell.value, list):
                images_list = cell.value
            else:
                images_list = [str(cell.value)]

            # Upload each image to S3
            uploaded_urls = []
            for img_value in images_list:
                if img_value:
                    # Same own-storage skip as the single-image path.
                    if self._is_own_s3_url(str(img_value)):
                        uploaded_urls.append(img_value)
                        continue
                    validate_file_url(str(img_value), "image")

                    image_key = f"images/{self.dataset_id}/{uuid.uuid4()}"
                    image_url = upload_image_to_s3(
                        str(img_value),
                        bucket_name="fi-customer-data-dev",
                        object_key=image_key,
                    )
                    uploaded_urls.append(image_url)

            return json.dumps(uploaded_urls), {}
        except Exception as e:
            raise ValueError(f"Failed to upload images: {str(e)}") from e

    def _convert_cell_to_document(self, cell):
        """Convert to document - uploads to S3"""
        if self._is_default_empty_value(cell.value, self.new_data_type):
            return None, {}

        try:
            # Validate the document URL before attempting upload
            validate_file_url(str(cell.value), "document")

            doc_key = f"documents/{self.dataset_id}/{uuid.uuid4()}"
            doc_url = upload_document_to_s3(
                str(cell.value),
                bucket_name="fi-customer-data-dev",
                object_key=doc_key,
            )
            return doc_url, {}
        except Exception as e:
            raise ValueError(f"Failed to upload document: {str(e)}") from e

    def _convert_cell_to_audio(self, cell):
        """Convert to audio - uploads to S3"""
        if not cell.value:
            return None, {}

        try:
            # Validate the audio URL before attempting upload
            validate_file_url(str(cell.value), "audio")

            audio_key = f"audio/{self.dataset_id}/{uuid.uuid4()}"
            audio_url, duration_seconds = upload_audio_to_s3_duration(
                str(cell.value),
                bucket_name="fi-customer-data-dev",
                object_key=audio_key,
                duration_seconds=(
                    cell.column_metadata.get("audio_duration_seconds")
                    if hasattr(cell, "column_metadata")
                    else None
                ),
            )
            return audio_url, {}
        except Exception as e:
            raise ValueError(f"Failed to upload audio: {str(e)}") from e


_CSV_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def sanitize_csv_cell(value):
    if isinstance(value, str) and value.startswith(_CSV_FORMULA_PREFIXES):
        return "'" + value
    return value


class DownloadDatasetView(APIView):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]
    # parser_classes = (MultiPartParser, FormParser, JSONParser)

    @swagger_auto_schema(
        responses={
            200: openapi.Response(
                "CSV export",
                schema=openapi.Schema(type=openapi.TYPE_FILE),
            ),
            **MODEL_HUB_ERROR_RESPONSES,
            503: ModelHubErrorResponseSerializer,
        }
    )
    def get(self, request, dataset_id, *args, **kwargs):
        try:
            # Resolve tenancy before exposing readiness or exported data.
            dataset = _request_dataset_queryset(request).filter(id=dataset_id).first()
            if dataset is None:
                return self._gm.not_found("Dataset not found")
            refusal = dataset_import_refusal(dataset)
            if refusal is not None:
                return refusal

            # Get all columns in the correct order
            _exp_sources = [
                SourceChoices.EXPERIMENT.value,
                SourceChoices.EXPERIMENT_EVALUATION.value,
                SourceChoices.EXPERIMENT_EVALUATION_TAGS.value,
            ]
            column_order = dataset.column_order or []
            if column_order:
                from django.db.models import Case, IntegerField, Value, When

                order_cases = [
                    When(id=uuid.UUID(col_id), then=Value(idx))
                    for idx, col_id in enumerate(column_order)
                ]
                columns = (
                    Column.objects.filter(dataset_id=dataset_id, deleted=False)
                    .annotate(
                        custom_order=Case(
                            *order_cases,
                            default=Value(len(column_order)),
                            output_field=IntegerField(),
                        )
                    )
                    .order_by("custom_order")
                )
            else:
                columns = Column.objects.filter(
                    dataset_id=dataset_id, deleted=False
                ).order_by("id")
            if dataset.source != DatasetSourceChoices.EXPERIMENT_SNAPSHOT.value:
                columns = columns.exclude(source__in=_exp_sources)

            # Create DataFrame
            rows = Row.objects.filter(dataset=dataset, deleted=False).order_by("order")

            # Initialize data dictionary with empty lists of the correct length
            num_rows = rows.count()
            data = {col.name: ["" for _ in range(num_rows)] for col in columns}

            # Fetch all cells in bulk to improve performance
            cells = Cell.objects.filter(
                row__in=rows, column__in=columns, deleted=False
            ).select_related("row", "column")

            # Create a mapping of (row_id, column_id) to cell value
            cell_mapping = {
                (str(cell.row_id), str(cell.column_id)): cell.value for cell in cells
            }

            # Fill the data dictionary
            for idx, row in enumerate(rows):
                for col in columns:
                    value = cell_mapping.get((str(row.id), str(col.id)), "")
                    data[col.name][idx] = sanitize_csv_cell(
                        value if value is not None else ""
                    )

            df = pd.DataFrame(data)
            df.columns = [sanitize_csv_cell(str(c)) for c in df.columns]

            # Convert to CSV buffer
            buffer = io.BytesIO()
            df.to_csv(buffer, index=False, encoding="utf-8")
            buffer.seek(0)

            # Create the response with the file
            filename = f"{dataset.name or 'dataset'}.csv"
            response = FileResponse(
                buffer, as_attachment=True, filename=filename, content_type="text/csv"
            )

            return response
        except (OperationalError, InterfaceError):
            raise
        except Exception:
            logger.exception("dataset_download_failed")
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_DOWNLOAD_DATASET")
            )


from rest_framework import serializers  # noqa: E402

from model_hub.models.choices import OwnerChoices  # noqa: E402


class TemplateEvalSerializer(serializers.Serializer):
    name = serializers.CharField(max_length=50)
    owner = serializers.CharField(max_length=50, default=OwnerChoices.SYSTEM.value)
    config = serializers.JSONField()  # JSONField is used for dictionary-like objects
    eval_tags = serializers.ListField(
        child=serializers.CharField(
            max_length=100
        ),  # Each tag is a string with max length of 100
        allow_empty=True,  # Allows empty lists
        required=False,  # Makes eval_tags optional
    )


class GetFunctionList(APIView):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    @swagger_auto_schema(
        responses={
            200: EvalFunctionListResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        }
    )
    def get(self, request, *args, **kwargs):
        try:
            eval_templates = EvalTemplate.no_workspace_objects.filter(
                name__in=FUNCTION_CONFIG_EVALS,
                owner=OwnerChoices.SYSTEM.value,
                organization__isnull=True,
                workspace__isnull=True,
                deleted=False,
            )

            # Serialize the eval templates
            serializer = EvalTemplateSerializer(eval_templates, many=True)

            return self._gm.success_response({"functions": serializer.data})
        except Exception as e:
            logger.error(f"Error in GetFunctionList: {str(e)}")
            return self._gm.bad_request(f"Error in GetFunctionList: {str(e)}")


class GetEvalsListView(APIView):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    @validated_request(
        query_serializer=DatasetEvaluationsQuerySerializer,
        responses={200: EvalListResponseSerializer, **MODEL_HUB_ERROR_RESPONSES},
    )
    def get(
        self, request, dataset_id=None, *args, **kwargs
    ):  # Changed from 'post' to 'get'
        try:
            # Get parameters from query params instead of request body
            search_text = request.GET.get("search_text", "").strip()
            eval_categories = request.GET.get("eval_categories")
            eval_type = request.GET.get("eval_type")
            eval_tags = request.GET.getlist("eval_tags[]") or request.GET.getlist(
                "eval_tags"
            )
            use_cases = request.GET.getlist("use_cases[]") or request.GET.getlist(
                "use_cases"
            )
            experiment_id = request.GET.get("experiment_id")
            order = request.GET.get("order")

            # Create a mock validated_data structure for compatibility
            validated_data = {
                "search_text": search_text,
                "eval_categories": eval_categories,
                "eval_type": eval_type,
                "eval_tags": eval_tags,
                "use_cases": use_cases,
            }
            search_text = validated_data.get("search_text", "").strip()
            eval_categories = validated_data.get("eval_categories")
            eval_type = validated_data.get("eval_type")
            eval_tags = validated_data.get("eval_tags")
            use_cases = validated_data.get("use_cases")
            organization = _request_organization(request)
            dataset = None
            if dataset_id:
                dataset = (
                    _request_dataset_queryset(request).filter(id=dataset_id).first()
                )
                if not dataset:
                    return self._gm.not_found("Dataset not found")

            all_evals = []

            if experiment_id and dataset_id:
                try:
                    experiment = ExperimentsTable.objects.get(
                        id=experiment_id, dataset=dataset, deleted=False
                    )
                except ExperimentsTable.DoesNotExist:
                    return self._gm.bad_request(
                        get_error_message("EXPERIMENT_NOT_FOUND")
                    )

                user_evals = (
                    experiment.user_eval_template_ids.all()
                    .filter(deleted=False, template__deleted=False)
                    .select_related("template")
                )
                if eval_type == "user":
                    all_evals.extend(
                        self._get_user_evals(
                            validated_data,
                            organization,
                            dataset_id,
                            search_text=search_text,
                            user_evals=user_evals,
                        )
                    )
            else:
                if eval_type:
                    if eval_type == "previously_configured":
                        all_evals.extend(
                            self._get_previously_configured_evals(
                                validated_data,
                                getattr(request, "organization", None)
                                or request.user.organization,
                                search_text=search_text,
                            )
                        )
                    elif eval_type == "user":
                        if not dataset_id:
                            return self._gm.bad_request(
                                get_error_message("MISSING_DATASET_ID")
                            )
                        all_evals.extend(
                            self._get_user_evals(
                                validated_data,
                                organization,
                                dataset_id,
                                search_text=search_text,
                                request=request,
                            )
                        )
                elif eval_tags:
                    all_evals.extend(
                        self._get_preset_evals(validated_data, search_text=search_text)
                    )
                else:
                    if eval_categories == "futureagi_built":
                        all_evals.extend(
                            self._get_preset_evals(
                                validated_data, search_text=search_text
                            )
                        )
                    elif eval_categories == "user_built":
                        all_evals.extend(
                            self._custom_build_evals(
                                validated_data,
                                organization,
                                search_text=search_text,
                            )
                        )

                    else:
                        # Default to fetching all evals
                        all_evals.extend(
                            self._get_preset_evals(
                                validated_data, search_text=search_text
                            )
                        )
                        all_evals.extend(
                            self._custom_build_evals(
                                validated_data,
                                organization,
                                search_text=search_text,
                            )
                        )
            eval_recommendations = ["Deterministic Evals"]
            if dataset:
                eval_recommendations = dataset.dataset_config.get(
                    "eval_recommendations", ["Deterministic Evals"]
                )
            if use_cases:
                all_items = []
                for use_case in use_cases:
                    all_items.extend(USE_CASE_MAPPING.get(use_case, []))

                eval_filters = set(all_items)
                filtered_evals = []
                for eval_item in all_evals:
                    if eval_item.get("name") in eval_filters:
                        filtered_evals.append(eval_item)
                    elif any(
                        use_case in eval_item.get("eval_template_tags", [])
                        for use_case in use_cases
                    ):
                        filtered_evals.append(eval_item)
                all_evals = filtered_evals

            # Apply ordering if specified
            if order == "simulate":
                all_evals = self._apply_simulate_ordering(all_evals)

            response = {
                "evals": all_evals,
                "eval_recommendations": eval_recommendations,
            }
            return self._gm.success_response(response)

        except Exception as e:
            logger.exception(f"Error in fetching the eval lists: {str(e)}")
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_GET_EVAL_LISTS")
            )

    def _apply_simulate_ordering(self, evals_list):
        """
        Orders the evals list based on eval_template_tags for simulate workflow.
        Priority order: AUDIO > CONVERSATION > IMAGE > TEXT > SAFETY > RAG > HALLUCINATION > FUNCTION > LLMS > FUTURE_EVALS > CUSTOM
        """
        from model_hub.utils.evals import (
            AUDIO,
            CONVERSATION,
            CUSTOM,
            FUNCTION,
            FUTURE_EVALS,
            HALLUCINATION,
            IMAGE,
            LLMS,
            RAG,
            SAFETY,
            TEXT,
        )

        # Define the priority order for simulate
        tag_priority = {
            AUDIO: 0,
            CONVERSATION: 1,
            TEXT: 2,
            CUSTOM: 3,
            SAFETY: 4,
            RAG: 5,
            HALLUCINATION: 6,
            FUNCTION: 7,
            LLMS: 8,
            FUTURE_EVALS: 9,
            IMAGE: 10,
        }

        def get_sort_key(eval_item):
            """
            Returns a tuple (priority, name) for sorting.
            Priority is based on tag pairs first, then individual tags.
            If no matching tag is found, it's given the lowest priority.
            """
            tags = eval_item.get("eval_template_tags", [])

            # Define special pairs that get highest priority
            priority_pairs = [
                (
                    AUDIO,
                    CONVERSATION,
                ),  # AUDIO + CONVERSATION pair gets highest priority
                (AUDIO, CUSTOM),
                (AUDIO, TEXT),
                # Add more pairs here as needed
            ]

            # Check for priority pairs first
            if tags and len(tags) >= 2:
                for pair in priority_pairs:
                    if pair[0] in tags and pair[1] in tags:
                        # Return negative priority to ensure pairs come first
                        return (-1, eval_item.get("name", ""))

            # Find the highest priority tag (lowest number)
            min_priority = 999  # Default for items without matching tags

            if tags:
                for tag in tags:
                    if tag in tag_priority:
                        min_priority = min(min_priority, tag_priority[tag])

            # Return tuple for sorting: (priority, name)
            # Items with same priority will be sorted alphabetically by name
            return (min_priority, eval_item.get("name", ""))

        # Sort the evals list
        sorted_evals = sorted(evals_list, key=get_sort_key)

        return sorted_evals

    def _get_preset_evals(self, validated_data, search_text):
        from model_hub.utils.eval_list import (
            derive_eval_type,
            derive_output_type,
        )

        eval_templates = EvalTemplate.no_workspace_objects.filter(
            organization__isnull=True, deleted=False, visible_ui=True
        )

        # IMPORTANT: do NOT call insert_evals_template() here.
        # That helper uses a legacy hardcoded Python list
        # (`model_hub/utils/evals.py:evals_template`) which has empty
        # `config.code` for code evals. It overwrites every system eval's
        # config via bulk_update, wiping the real code that the
        # YAML-based `seed_system_evals` command installs — so users see
        # system code evals with no code and no variables in the picker.
        #
        # The authoritative seeder is now `seed_system_evals` (YAML-based)
        # which runs at deploy time. Reading from the DB directly is the
        # correct behaviour at request time.

        if search_text:
            from model_hub.utils.eval_list import normalize_search_for_name

            eval_templates = eval_templates.filter(
                normalize_search_for_name(search_text)
            )

        if validated_data.get("eval_tags"):
            eval_templates = eval_templates.filter(
                eval_tags__overlap=validated_data.get("eval_tags")
            )

        run_evals = []
        # Fetch the fields we need for the picker's display:
        # eval_type / output_type_normalized drive the type and output
        # badges; updated_at drives the Last Updated column; model is
        # used to compute is_model_required; owner is used for the
        # "created by" label.
        eval_templates = list(
            eval_templates.values(
                "id",
                "name",
                "config",
                "eval_tags",
                "description",
                "eval_type",
                "output_type_normalized",
                "updated_at",
                "created_at",
                "owner",
                "model",
            )
        )

        for template in eval_templates:
            is_model_present = False
            # for template in eval_templates:
            if template.get("config", {}).get("config", {}).get("model"):
                is_model_present = True
            if template.get("name") not in NOT_UI_EVALS:
                # Resolve the true eval_type (llm/code/agent). Prefer the
                # dedicated field; fall back to tag/config derivation for
                # legacy rows that pre-date the field.
                _eval_type = template.get("eval_type")
                if not _eval_type:
                    # Build a proxy object with the fields derive_eval_type
                    # reads — it only needs eval_type, config, eval_tags.
                    class _Proxy:
                        pass

                    proxy = _Proxy()
                    proxy.eval_type = None
                    proxy.config = template.get("config") or {}
                    proxy.eval_tags = template.get("eval_tags") or []
                    _eval_type = derive_eval_type(proxy)

                _output_type = template.get("output_type_normalized")
                if not _output_type:

                    class _Proxy2:
                        pass

                    proxy2 = _Proxy2()
                    proxy2.config = template.get("config") or {}
                    _output_type = derive_output_type(proxy2)

                run_evals.append(
                    {
                        "id": str(template.get("id")),
                        "name": template.get("name"),
                        "eval_template_name": template.get("name"),
                        "eval_required_keys": template.get("config", {}).get(
                            "required_keys", []
                        ),
                        "eval_template_tags": template.get("eval_tags"),
                        "description": template.get("description"),
                        "is_model_required": is_model_present,
                        "type": "futureagi_built",
                        # Fields the picker frontend needs:
                        "eval_type": _eval_type,
                        "output_type": _output_type,
                        "created_by_name": "System",
                        "owner": "system",
                        "updated_at": template.get("updated_at"),
                        "created_at": template.get("created_at"),
                        "model": template.get("model") or "",
                        "template_type": "single",
                    }
                )

        return run_evals

    def _get_user_evals(
        self,
        validated_data,
        organization,
        dataset_id,
        search_text,
        user_evals=None,
        request=None,
    ):
        from model_hub.utils.eval_list import build_user_eval_list_items

        # When `user_evals` is provided the caller is in experiment scope
        # (evals keyed via experiment.user_eval_template_ids). Runtime state
        # for experiment evals lives on the EXPERIMENT_EVALUATION column, not
        # on UserEvalMetric.status (which stores a marker value).
        is_experiment_scope = user_evals is not None

        if user_evals is None:
            if request is not None:
                user_evals = _request_user_eval_metric_queryset(
                    request, dataset_id
                ).select_related("template", "eval_group")
            else:
                user_evals = UserEvalMetric.objects.select_related(
                    "template", "eval_group"
                ).filter(
                    dataset_id=dataset_id,
                    organization=organization,
                    deleted=False,
                )
            user_evals = user_evals.filter(
                Q(template__visible_ui=True) | Q(template__name="answer_similarity"),
                show_in_sidebar=True,
                template__deleted=False,
            )
        else:
            # Filter by show_in_sidebar even when user_evals is provided
            user_evals = user_evals.filter(
                Q(template__visible_ui=True) | Q(template__name="answer_similarity"),
                show_in_sidebar=True,
            )

        if search_text:
            from model_hub.utils.eval_list import normalize_search_for_name

            user_evals = user_evals.filter(normalize_search_for_name(search_text))

        if validated_data.get("eval_tags"):
            user_evals = user_evals.filter(
                eval_tags__overlap=validated_data.get("eval_tags")
            )

        return build_user_eval_list_items(
            user_evals, is_experiment_scope=is_experiment_scope
        )

    def _custom_build_evals(self, validated_data, organization, search_text):
        from model_hub.models.evals_metric import EvalTemplateVersion, Evaluator
        from model_hub.utils.eval_list import (
            derive_eval_type,
            derive_output_type,
            get_created_by_name,
        )

        eval_templates = (
            EvalTemplate.objects.filter(
                organization=organization,
                owner=OwnerChoices.USER.value,
                deleted=False,
                visible_ui=True,
            )
            # Decision trees run through their own routes, not dataset columns.
            .exclude(eval_type="dag")
            # Prefetch the relations get_created_by_name() walks so it reads
            # from memory instead of issuing a query per template (N+1 on
            # model_hub_evaluator, model_hub_eval_template_version and
            # accounts_organization — CORE-BACKEND-10TP / CORE-BACKEND-1161).
            # to_attr names match what get_created_by_name() looks for.
            .prefetch_related(
                Prefetch(
                    "evaluators",
                    queryset=Evaluator.objects.select_related("user").filter(
                        user__isnull=False
                    )[:1],
                    to_attr="_prefetched_evaluators",
                ),
                Prefetch(
                    "versions",
                    queryset=EvalTemplateVersion.objects.select_related(
                        "created_by"
                    ).order_by("version_number"),
                    to_attr="_prefetched_versions",
                ),
            )
            .select_related("organization")
        )

        if search_text:
            from model_hub.utils.eval_list import normalize_search_for_name

            eval_templates = eval_templates.filter(
                normalize_search_for_name(search_text)
            )

        if validated_data.get("eval_tags"):
            eval_templates = eval_templates.filter(
                eval_tags__overlap=validated_data.get("eval_tags")
            )

        run_evals = []
        # For user evals we need the full model instance (not .values())
        # because get_created_by_name walks the `evaluators` / `versions`
        # relations to resolve the creator. The eval set is org-scoped so
        # the row count stays small.
        for template in eval_templates:
            is_model_present = False
            if (template.config or {}).get("config", {}).get("model"):
                is_model_present = True
            if template.name in NOT_UI_EVALS:
                continue

            # Real eval_type / output_type — prefer the dedicated fields,
            # fall back to tag-based derivation for legacy rows.
            _eval_type = template.eval_type or derive_eval_type(template)
            _output_type = template.output_type_normalized or derive_output_type(
                template
            )

            run_evals.append(
                {
                    "id": str(template.id),
                    "name": template.name,
                    "eval_template_name": template.name,
                    "eval_required_keys": (template.config or {}).get(
                        "required_keys", []
                    ),
                    "eval_template_tags": template.eval_tags,
                    "description": template.description,
                    "is_model_required": is_model_present,
                    "type": "user_built",
                    # Fields the picker frontend needs:
                    "eval_type": _eval_type,
                    "output_type": _output_type,
                    "created_by_name": get_created_by_name(template),
                    "owner": "user",
                    "updated_at": template.updated_at,
                    "created_at": template.created_at,
                    "model": template.model or "",
                    "template_type": template.template_type or "single",
                }
            )

        return run_evals

    def _get_previously_configured_evals(
        self, validated_data, organization, search_text
    ):
        eval_templates = EvalTemplate.objects.filter(
            organization=organization, deleted=False, visible_ui=True
        ).exclude(eval_type="dag")
        if search_text:
            from model_hub.utils.eval_list import normalize_search_for_name

            eval_templates = eval_templates.filter(
                normalize_search_for_name(search_text)
            )

        if validated_data.get("eval_tags"):
            eval_templates = eval_templates.filter(
                eval_tags__overlap=validated_data.get("eval_tags")
            )

        run_evals = []
        eval_templates = list(
            eval_templates.values("id", "name", "config", "eval_tags", "description")
        )
        for template in eval_templates:
            is_model_present = False
            if template.get("config", {}).get("config", {}).get("model"):
                is_model_present = True
            run_evals.append(
                {
                    "id": str(template.get("id")),
                    "name": template.get("name"),
                    "eval_template_name": template.get("name"),
                    "eval_required_keys": template.get("config", {}).get(
                        "required_keys", []
                    ),
                    "eval_template_tags": template.get("eval_tags"),
                    "description": template.get("description"),
                    "is_model_required": is_model_present,
                }
            )

        return run_evals


class GetEvalConfigView(APIView):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    @validated_request(
        query_serializer=EvalConfigQuerySerializer,
        responses={
            200: ModelHubEvalConfigResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
    )
    def get(self, request, *args, **kwargs):
        try:
            eval_id = request.validated_query_data["eval_id"]
            organization = _request_organization(request)

            template = self._get_accessible_template(eval_id, request)
            if template is None:
                return self._gm.bad_request(get_error_message("MISSING_EVAL_TEMPLATE"))
            if template.owner == "user":
                eval_data = self._get_user_structure(template)
                eval_data.update({"owner": "user", "type": "user_built"})
                return self._gm.success_response(eval_data)
            else:
                eval_data = self._get_preset_structure(template, organization, request)
                eval_data.update({"owner": "system", "type": "futureagi_built"})
                return self._gm.success_response(eval_data)

        except Exception as e:
            logger.exception(f"Error in fetching eval structure: {str(e)}")
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_GET_EVAL_STRUCTURE")
            )

    def _get_accessible_template(self, template_id, request):
        # The same rule as every other place that opens an eval: the list
        # shows no-workspace user evals in every workspace.
        from model_hub.views.separate_evals import accessible_eval_templates_q

        return (
            EvalTemplate.no_workspace_objects.filter(id=template_id, deleted=False)
            .filter(accessible_eval_templates_q(request))
            .first()
        )

    def _get_preset_structure(self, template, organization, request=None):
        try:
            from copy import deepcopy

            final_config = deepcopy(template.config.get("config", {}))
            function_params_schema, params = params_with_defaults_for_response(
                template.config, {}
            )
            if has_function_params_schema(template.config):
                final_config = {
                    key: value
                    for key, value in final_config.items()
                    if key not in function_params_schema
                }

            final_mapping = {}
            for key in template.config.get("required_keys", []):
                final_mapping[key] = ""

            eval_data = {
                "id": str(template.id),
                "template_id": str(template.id),
                "name": template.name,
                "description": template.description,
                "criteria": template.criteria,
                "eval_tags": template.eval_tags,
                "template_name": template.name,
                "required_keys": template.config.get("required_keys", []),
                "optional_keys": template.config.get("optional_keys", []),
                "variable_keys": template.config.get("variable_keys", []),
                "eval_type_id": template.config.get("eval_type_id", False),
                "function_eval": template.config.get("function_eval", False),
                "run_prompt_column": template.config.get("run_prompt_column", False),
                "mapping": final_mapping,
                "config": final_config,
                "params": params,
                "function_params_schema": function_params_schema,
                "model": template.model,
                "output": template.config.get("output", ""),
                "config_params_desc": template.config.get("config_params_desc", {}),
                "config_params_option": strip_turing_from_config_options(
                    template.config.get("config_params_option", {})
                ),
                "param_modalities": template.config.get("param_modalities", {}),
                "multi_choice": bool(getattr(template, "multi_choice", False)),
                "kb_id": None,
                "error_localizer": template.error_localizer_enabled,
                "api_key_available": (
                    (
                        limit_to_readable_workspace(
                            ApiKey.objects.filter(
                                organization=organization, provider="openai"
                            ),
                            request,
                            organization=organization,
                        ).exists()
                        if organization is not None and request is not None
                        else False
                    )
                    or "openai"
                    in get_gateway_provider_names(
                        getattr(organization, "id", organization)
                    )
                ),
            }

            return {"eval": eval_data}
        except Exception as e:
            logger.exception(f"Error in fetching eval structure: {str(e)}")
            raise e

    def _get_user_structure(self, template):
        try:
            from copy import deepcopy

            final_config = deepcopy(template.config.get("config", {}))
            function_params_schema, params = params_with_defaults_for_response(
                template.config, {"params": template.config.get("params", {})}
            )
            if has_function_params_schema(template.config):
                final_config = {
                    key: value
                    for key, value in final_config.items()
                    if key not in function_params_schema
                }

            final_mapping = {}
            for key in template.config.get("required_keys", []):
                final_mapping[key] = template.config.get("mapping", {}).get(key, "")

            choices_dict = template.config.get("choices_map", None)
            if choices_dict:
                choices = list(choices_dict.keys())
                final_config["choices_map"] = choices_dict
            else:
                choices = (
                    ["Passed", "Failed"]
                    if template.config.get("output") == "Pass/Fail"
                    else []
                )
            eval_data = {
                "id": str(template.id),
                "template_id": str(template.id),
                "name": template.name,
                "reason_column": template.config.get("reason_column", False),
                "eval_type_id": template.config.get("eval_type_id", False),
                "function_eval": template.config.get("function_eval", False),
                "eval_tags": template.eval_tags,
                "description": template.description,
                "criteria": template.criteria,
                "model": template.model,
                "required_keys": template.config.get("required_keys", []),
                "optional_keys": template.config.get("optional_keys", []),
                "variable_keys": template.config.get("variable_keys", []),
                "run_prompt_column": template.config.get("run_prompt_column", False),
                "template_name": template.name,
                "mapping": final_mapping,
                "config": final_config,
                "params": params,
                "function_params_schema": function_params_schema,
                "output": template.config.get("output", ""),
                "config_params_desc": template.config.get("config_params_desc", {}),
                "config_params_option": strip_turing_from_config_options(
                    template.config.get("config_params_option", {})
                ),
                "param_modalities": template.config.get("param_modalities", {}),
                "choices": choices,
                "multi_choice": bool(getattr(template, "multi_choice", False)),
                "check_internet": template.config.get("check_internet", False),
            }

            return {"eval": eval_data}
        except Exception as e:
            logger.exception(f"Error in fetching eval structure: {str(e)}")
            raise e


class GetEvalStructureView(APIView):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    @validated_request(
        query_serializer=EvalStructureQuerySerializer,
        responses={200: EvalStructureResponseSerializer, **MODEL_HUB_ERROR_RESPONSES},
    )
    def get(
        self, request, eval_id, dataset_id=None, *args, **kwargs
    ):  # Changed from 'post' to 'get'
        try:
            eval_type = request.validated_query_data["eval_type"]
            dataset = None
            if dataset_id:
                dataset = (
                    _request_dataset_queryset(request).filter(id=dataset_id).first()
                )
                if not dataset:
                    return self._gm.not_found("Dataset not found")

            if eval_type == "preset" or eval_type == "previously_configured":
                return self._get_preset_structure(eval_id, request)
            else:  # user
                if not dataset_id:
                    return self._gm.bad_request(get_error_message("DATASET_ID_MISSING"))
                return self._get_user_structure(
                    eval_id,
                    dataset_id,
                    request,
                )

        except Exception as e:
            logger.exception(f"Error in fetching eval structure: {str(e)}")
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_GET_EVAL_STRUCTURE")
            )

    def _get_preset_structure(self, template_id, request):
        organization = _request_organization(request)
        template = (
            _request_eval_template_queryset(request).filter(id=template_id).first()
        )
        if not template:
            return self._gm.not_found("Eval template not found")

        final_config = template.config.get("config", {})
        function_params_schema, params = params_with_defaults_for_response(
            template.config, {}
        )
        if has_function_params_schema(template.config):
            final_config = {
                key: value
                for key, value in final_config.items()
                if key not in function_params_schema
            }
        eval_type_id = template.config.get("eval_type_id")

        final_mapping = {}
        for key in template.config.get("required_keys", []):
            final_mapping[key] = ""

        eval_data = {
            "id": str(template.id),
            "template_id": str(template.id),
            "name": template.name,
            "description": template.description,
            "eval_tags": template.eval_tags,
            "template_name": template.name,
            "required_keys": template.config.get("required_keys", []),
            "optional_keys": template.config.get("optional_keys", []),
            "variable_keys": template.config.get("variable_keys", []),
            "run_prompt_column": template.config.get("run_prompt_column", False),
            "mapping": final_mapping,
            "config": final_config,
            "params": params,
            "function_params_schema": function_params_schema,
            "eval_type_id": eval_type_id,
            "models": template.config.get("models", ""),
            "output": template.config.get("output", ""),
            "config_params_desc": template.config.get("config_params_desc", {}),
            "config_params_option": strip_turing_from_config_options(
                template.config.get("config_params_option", {})
            ),
            "kb_id": None,
            "error_localizer": template.error_localizer_enabled,
            "choices": template.choices,
            "api_key_available": (
                ApiKey.objects.filter(
                    organization=organization, provider="openai"
                ).exists()
                or "openai"
                in get_gateway_provider_names(getattr(organization, "id", organization))
            ),
        }

        return self._gm.success_response({"eval": eval_data})

    def _get_user_structure(self, eval_id, dataset_id, request):
        eval = (
            _request_user_eval_metric_queryset(request, dataset_id)
            .filter(id=eval_id)
            .first()
        )
        if not eval:
            return self._gm.not_found("Eval not found")

        template = (
            _request_eval_template_queryset(request).filter(id=eval.template_id).first()
        )
        if template is None:
            return self._gm.not_found("Eval template not found")
        corresponding_column_id = Column.objects.filter(
            source_id=str(eval.id), deleted=False
        ).values_list("id", flat=True)
        if corresponding_column_id:
            corresponding_column_id = corresponding_column_id[0]

        from copy import deepcopy

        final_config = deepcopy(template.config.get("config", {}))
        normalized_runtime_config = normalize_eval_runtime_config(
            template.config,
            eval.config,
        )
        function_params_schema, params = params_with_defaults_for_response(
            template.config, normalized_runtime_config
        )
        if has_function_params_schema(template.config):
            final_config = {
                key: value
                for key, value in final_config.items()
                if key not in function_params_schema
            }
        saved_inner = (
            eval.config.get("config", {}) if isinstance(eval.config, dict) else {}
        )
        for key in final_config:
            if key in saved_inner and isinstance(final_config[key], dict):
                saved_val = saved_inner.get(key, "")
                if isinstance(saved_val, dict) and "default" in saved_val:
                    saved_val = saved_val.get("default", "")
                final_config[key]["default"] = saved_val

        eval_type_id = template.config.get("eval_type_id")
        final_mapping = {}
        for key in template.config.get("required_keys", []):
            final_mapping[key] = eval.config.get("mapping", {}).get(key, "")

        eval_data = {
            "id": str(eval.id),
            "template_id": str(template.id),
            "name": eval.name,
            "eval_type_id": eval_type_id,
            "eval_type": template.eval_type,
            "reason_column": eval.config.get("reason_column", False),
            "eval_tags": template.eval_tags,
            "description": template.description,
            "instance_description": eval.config.get("description", ""),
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
            "selected_model": eval.model,
            "error_localizer": eval.error_localizer,
            "kb_id": eval.kb_id,
            "output": template.config.get("output", ""),
            "config_params_desc": template.config.get("config_params_desc", {}),
            "config_params_option": strip_turing_from_config_options(
                template.config.get("config_params_option", {})
            ),
            "run_config": run_settings(eval.config.get("run_config", {})),
            "pinned_version_id": (
                str(eval.pinned_version_id) if eval.pinned_version_id else None
            ),
            "pin_source": pin_source_for_metric(eval),
        }

        return self._gm.success_response({"eval": eval_data})


class StartEvalsProcess(APIView):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    @validated_request(
        request_serializer=StartEvalsProcessRequestSerializer,
        responses={
            200: DevelopDatasetMessageResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
    )
    def post(self, request, dataset_id, *args, **kwargs):
        try:
            request_data = request.validated_data
            user_eval_ids = request_data.get("user_eval_ids", [])
            experiment_id = request_data.get("experiment_id")
            requested_eval_ids = {str(eval_id) for eval_id in user_eval_ids}

            # Experiment evals are orchestrated by a Temporal workflow — delegate
            # to the experiment rerun-cells view so the workflow fires correctly
            # rather than duplicating its ~120 lines of state-reset + dispatch.
            if experiment_id:
                if not user_eval_ids:
                    return self._gm.bad_request(get_error_message("MISSSING_EVAL_IDS"))
                from model_hub.views.experiments import ExperimentRerunCellsV2View

                request._full_data = {
                    "user_eval_metric_ids": user_eval_ids,
                    "failed_only": request_data.get("failed_only", False),
                }
                return ExperimentRerunCellsV2View().post(
                    request, experiment_id=experiment_id
                )

            if not user_eval_ids:
                return self._gm.bad_request(get_error_message("MISSSING_EVAL_IDS"))

            dataset = _request_dataset_queryset(request).filter(id=dataset_id).first()
            if not dataset:
                return self._gm.not_found("Dataset not found")

            refusal = dataset_import_refusal(dataset)
            if refusal is not None:
                return refusal

            eval_metrics = list(
                _request_user_eval_metric_queryset(request, dataset_id)
                .filter(id__in=user_eval_ids)
                .select_related("dataset", "template")
            )
            if {str(metric.id) for metric in eval_metrics} != requested_eval_ids:
                return self._gm.not_found("Eval not found")

            from model_hub.utils.eval_validators import validate_metric_required_mapping

            for metric in eval_metrics:
                if metric.column_deleted:
                    return self._gm.bad_request(
                        f"{get_error_message('COLUMN_DELETED')} {metric.name}"
                    )
                try:
                    validate_metric_required_mapping(metric)
                except ValueError as err:
                    return self._gm.bad_request(str(err))

            from model_hub.services.external_metrics import external_execution_refusal

            refusal = external_execution_refusal(metric.id for metric in eval_metrics)
            if refusal:
                return self._gm.bad_request(refusal)

            # Update status for all specified evals
            updated = UserEvalMetric.objects.filter(
                id__in=[metric.id for metric in eval_metrics],
            ).update(status=StatusType.NOT_STARTED.value)

            if updated == 0:
                return self._gm.bad_request(get_error_message("EVALS_NOT_FOUND"))

            source_ids = [str(metric.id) for metric in eval_metrics]
            Cell.objects.filter(
                column__dataset=dataset,
                column__source_id__in=source_ids,
                deleted=False,
            ).update(status=CellStatus.RUNNING.value)
            existing_columns = {
                str(col.source_id): col
                for col in list(
                    Column.objects.filter(
                        dataset=dataset, source=SourceChoices.EVALUATION.value
                    )
                )
            }

            column_order = dataset.column_order or []
            column_config = dataset.column_config or {}
            column_order_changed = False

            for user_eval_metric in eval_metrics:
                data_type = infer_eval_result_column_data_type(
                    user_eval_metric.template
                )
                # Precreate the result using the selected jury version.
                from model_hub.services.jury_versions import jury_result_column_type

                data_type = jury_result_column_type(user_eval_metric, data_type)

                source_id = str(user_eval_metric.id)
                column = existing_columns.get(str(source_id))
                if not column:
                    column = Column.objects.create(
                        source_id=source_id,
                        name=user_eval_metric.name,
                        data_type=data_type,
                        source=SourceChoices.EVALUATION.value,
                        dataset=user_eval_metric.dataset,
                    )

                    reason_source_id = f"{column.id}-sourceid-{user_eval_metric.id}"
                    reason_column = Column.objects.create(
                        name=f"{user_eval_metric.name}-reason",
                        data_type=DataTypeChoices.TEXT.value,
                        source=SourceChoices.EVALUATION_REASON.value,
                        dataset=user_eval_metric.dataset,
                        source_id=reason_source_id,
                    )
                    column_order.extend([str(column.id), str(reason_column.id)])
                    column_config[str(column.id)] = {
                        "is_visible": True,
                        "is_frozen": None,
                    }
                    column_config[str(reason_column.id)] = {
                        "is_visible": True,
                        "is_frozen": None,
                    }
                    column_order_changed = True
                else:
                    # Retype the existing result for the selected jury version.
                    from model_hub.services.composite_result_columns import (
                        retype_existing_result_column,
                    )

                    column = retype_existing_result_column(
                        user_eval_metric, column, data_type
                    )
                    # Reconcile: ensure reason column is in column_order
                    # (may have been dropped by a concurrent column_order overwrite)
                    reason_col = Column.objects.filter(
                        dataset=dataset,
                        source=SourceChoices.EVALUATION_REASON.value,
                        source_id__startswith=f"{column.id}-sourceid-",
                        deleted=False,
                    ).first()
                    if reason_col and str(reason_col.id) not in column_order:
                        if str(column.id) in column_order:
                            eval_idx = column_order.index(str(column.id))
                            column_order.insert(eval_idx + 1, str(reason_col.id))
                        else:
                            column_order.extend([str(column.id), str(reason_col.id)])
                        column_order_changed = True

                Cell.objects.filter(
                    column__dataset=dataset,
                    column__source_id=source_id,
                    deleted=False,
                ).update(status=CellStatus.RUNNING.value)

            if column_order_changed:
                dataset.column_order = column_order
                dataset.column_config = column_config
                dataset.save(update_fields=["column_order", "column_config"])

            return self._gm.success_response(
                f"Successfully updated {updated} eval(s) status"
            )

        except Exception as e:
            logger.exception(f"Error in starting evaluation process: {str(e)}")
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_START_EVAL_PROCESS")
            )


class DeleteEvalsView(APIView):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    @validated_request(
        request_serializer=DeleteUserEvalRequestSerializer,
        responses={
            200: DevelopDatasetMessageResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
    )
    def delete(self, request, dataset_id, eval_id, *args, **kwargs):
        try:
            delete_column = request.validated_data.get("delete_column", False)
            experiment_id = request.validated_data.get("experiment_id")
            organization = _request_organization(request)
            dataset = _request_dataset_queryset(request).filter(id=dataset_id).first()
            if not dataset:
                return self._gm.not_found("Dataset not found")
            now = timezone.now()
            eval_queryset = _request_user_eval_metric_queryset(request, dataset_id)
            experiment = None
            if experiment_id:
                experiment, eval_queryset = _experiment_eval_scope(
                    request, dataset, experiment_id
                )
                if experiment is None:
                    return self._gm.not_found("Experiment not found")
            eval_metric = eval_queryset.filter(id=eval_id).first()
            if not eval_metric:
                return self._gm.not_found("Eval not found")

            # Experiments must retain at least one eval — the creation flow
            # validates this via CreateExperimentSerializer; mirror it here
            # so the delete path can't leave an experiment in a state the
            # create flow wouldn't accept.
            if experiment is not None:
                if experiment.user_eval_template_ids.filter(deleted=False).count() <= 1:
                    return self._gm.bad_request(
                        "Cannot delete the last evaluation. "
                        "An experiment must have at least one evaluation."
                    )

            # Stop any in-flight eval runner before deleting columns
            if delete_column and eval_metric.status in (
                StatusType.RUNNING.value,
                StatusType.NOT_STARTED.value,
                StatusType.EXPERIMENT_EVALUATION.value,
            ):
                try:
                    from tfc.utils.distributed_state import evaluation_tracker

                    evaluation_tracker.request_cancel(
                        eval_metric.id, reason="eval_deleted"
                    )
                except Exception:
                    pass
                from model_hub.utils.eval_cell_status import mark_eval_cells_stopped

                mark_eval_cells_stopped(
                    eval_metric, reason="Evaluation deleted by user"
                )

            if delete_column:
                if experiment_id:
                    # Experiment evals: one EXPERIMENT_EVALUATION column per EDT
                    # with source_id "{edt_id}-{col_id}-sourceid-{metric_id}",
                    # plus reason columns "{col_id}-sourceid-{metric_id}". The
                    # dataset-style source_id=eval_metric.id lookup finds
                    # nothing here, so match by suffix, but only in the dataset
                    # the experiment writes to (its snapshot, or its own
                    # dataset when it has none) and, for per-EDT + tag columns,
                    # only under this experiment's EDT ids.
                    eval_dataset_id = (
                        experiment.snapshot_dataset_id or experiment.dataset_id
                    )
                    edt_prefixes = Q()
                    for edt_id in (
                        ExperimentDatasetTable.all_objects.filter(
                            Q(experiment=experiment)
                            | Q(experiments_datasets_created=experiment)
                        )
                        .values_list("id", flat=True)
                        .distinct()
                    ):
                        edt_prefixes |= Q(source_id__startswith=f"{edt_id}-")
                    per_edt_q = Q(source=SourceChoices.EVALUATION_REASON.value)
                    if edt_prefixes:
                        per_edt_q |= edt_prefixes & Q(
                            source__in=[
                                SourceChoices.EXPERIMENT_EVALUATION.value,
                                SourceChoices.EXPERIMENT_EVALUATION_TAGS.value,
                            ]
                        )
                    per_edt_cols = list(
                        Column.objects.filter(
                            per_edt_q,
                            dataset_id=eval_dataset_id,
                            source_id__endswith=f"-sourceid-{eval_metric.id}",
                            deleted=False,
                        )
                    )
                    # Soft-delete the metric alongside the per-EDT columns/cells.
                    # Previously this branch only cleaned up columns + cells and
                    # left eval_metric.deleted=False — the eval lived on as a
                    # ghost record (still in the sidebar, broken on rerun).
                    #
                    # We can't call ``delete_eval_column_and_dependents`` here
                    # because that service collects related columns by
                    # ``source_id__startswith=f"{column.id}-sourceid-"`` —
                    # experiment columns live under a different shape
                    # (``source_id__endswith=f"-sourceid-{metric.id}"`` across
                    # multiple sources). So we hand-roll the cell/column delete
                    # but share ``prune_dataset_columns`` for the dataset config
                    # update — that way ``column_order`` and ``column_config``
                    # stay in sync on both delete paths.
                    from model_hub.services.column_service import (
                        prune_dataset_columns,
                    )

                    with transaction.atomic():
                        if per_edt_cols:
                            col_ids = [c.id for c in per_edt_cols]
                            snapshot_dataset = per_edt_cols[0].dataset
                            Cell.objects.filter(
                                column_id__in=col_ids, deleted=False
                            ).update(deleted=True, deleted_at=now)
                            # Match rename's Dataset-before-Column lock order.
                            prune_dataset_columns(snapshot_dataset, col_ids)
                            Column.objects.filter(id__in=col_ids).update(
                                deleted=True, deleted_at=now
                            )
                        eval_metric.deleted = True
                        eval_metric.deleted_at = now
                        eval_metric.save(update_fields=["deleted", "deleted_at"])
                else:
                    # SELECT + service call + metric soft-delete all in one
                    # atomic. If the column got deleted between the SELECT and
                    # the service call, the service's inner queryset filters
                    # deleted=False and no-ops — safe either way.
                    from model_hub.services.column_service import (
                        delete_eval_column_and_dependents,
                    )

                    with transaction.atomic():
                        column = Column.objects.filter(
                            source_id=eval_metric.id,
                            dataset=dataset,
                            deleted=False,
                        ).first()
                        if column:
                            # delete_eval_column_and_dependents flags ALL metrics
                            # referencing this column with column_deleted=True,
                            # including eval_metric. That flag is immediately
                            # superseded by deleted=True below, so it is never
                            # visible — this is deliberate behaviour.
                            delete_eval_column_and_dependents(column, organization.id)
                        eval_metric.deleted = True
                        eval_metric.deleted_at = now
                        eval_metric.save(update_fields=["deleted", "deleted_at"])
            else:
                # Only hide from sidebar if delete_column is False
                eval_metric.show_in_sidebar = False
                eval_metric.save()

            return self._gm.success_response("Eval deleted successfully")

        except Http404:
            return self._gm.not_found("Eval not found")
        except Exception as e:
            logger.exception(f"Error in deleting evaluation: {str(e)}")
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_DELETE_EVALUATION")
            )


class DeleteTemplateEvalsView(APIView):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    def delete(self, request, dataset_id, eval_id, *args, **kwargs):
        try:
            dataset = _request_dataset_queryset(request).filter(id=dataset_id).first()
            if not dataset:
                return self._gm.not_found("Dataset not found")

            eval_template = (
                _request_eval_template_queryset(request, include_system=False)
                .filter(id=eval_id)
                .first()
            )
            if not eval_template:
                return self._gm.not_found("Eval template not found")

            from model_hub.views.separate_evals import (
                _caller_may_delete_org_level_eval_template,
            )

            if eval_template.workspace_id is None and not (
                _caller_may_delete_org_level_eval_template(
                    request, _request_organization(request)
                )
            ):
                return self._gm.forbidden_response(
                    "Only organization Admins and Owners may delete organization-level evaluation templates"
                )

            eval_template.deleted = True
            eval_template.deleted_at = timezone.now()
            eval_template.save(update_fields=["deleted", "deleted_at"])
            return self._gm.success_response("Eval deleted successfully")

        except Http404:
            return self._gm.not_found("Eval template not found")
        except Exception as e:
            logger.exception(f"Error in deleting eval template: {str(e)}")
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_DELETE_EVAL_TEMP")
            )


class EditAndRunUserEvalView(APIView):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    @staticmethod
    def _coerce_bool(value):
        if isinstance(value, str):
            return value.strip().lower() not in {"false", "0", "no", ""}
        return bool(value)

    @staticmethod
    def _with_pass_threshold(config, threshold):
        """A copy of a saved evaluation's config with its pass threshold set.

        The threshold is a run setting, not part of the evaluation's
        definition. It goes in run_config, which every run and the evaluation
        list read first (resolve_pass_threshold). Where an older config also
        holds a threshold at its top level or in its definition, that copy
        gets the same value, so the config never says two things.
        """
        updated = copy.deepcopy(config) if isinstance(config, dict) else {}
        run_config = updated.get("run_config")
        run_config = dict(run_config) if isinstance(run_config, dict) else {}
        run_config["pass_threshold"] = threshold
        updated["run_config"] = run_config
        for holder in (updated, updated.get("config")):
            if isinstance(holder, dict) and "pass_threshold" in holder:
                holder["pass_threshold"] = threshold
        return updated

    @staticmethod
    def _with_higher_is_better(config, higher_is_better):
        """A copy of a saved evaluation's config with its score direction set.

        Direction is a run setting, not part of the evaluation's definition.
        It goes in run_config, which runs, results and the evaluation list
        read first. Where an older config also holds higher_is_better at its
        top level or in its definition, that copy gets the same value, so the
        config never says two things.
        """
        updated = copy.deepcopy(config) if isinstance(config, dict) else {}
        run_config = updated.get("run_config")
        run_config = dict(run_config) if isinstance(run_config, dict) else {}
        run_config["higher_is_better"] = bool(higher_is_better)
        updated["run_config"] = run_config
        for holder in (updated, updated.get("config")):
            if isinstance(holder, dict) and "higher_is_better" in holder:
                holder["higher_is_better"] = bool(higher_is_better)
        return updated

    def _hand_over_rescore(self, request, experiment, eval_metric):
        """Score a saved experiment evaluation with the experiment's own
        evaluation-only rerun, the door Run evaluations uses.

        The edit is saved already. When the rerun does not start, the answer
        says the change is saved and not scored, naming the rerun's reason
        only when it is one of its fixed sentences.
        """
        from model_hub.views.experiments import ExperimentRerunCellsV2View

        request._full_data = {
            "user_eval_metric_ids": [str(eval_metric.id)],
            "failed_only": False,
        }
        try:
            response = ExperimentRerunCellsV2View().post(
                request, experiment_id=experiment.id
            )
        except Exception:
            logger.exception(
                "edit_and_run_rescore_not_started",
                experiment_id=str(experiment.id),
                eval_id=str(eval_metric.id),
            )
            return self._gm.custom_error_response(409, SAVED_NOT_SCORED)
        if 200 <= response.status_code < 300:
            return self._gm.success_response(EDIT_QUEUED)
        reason = _hand_over_reason(response)
        return self._gm.custom_error_response(
            409,
            SAVED_NOT_SCORED_BECAUSE.format(reason=reason)
            if reason
            else SAVED_NOT_SCORED,
        )

    @validated_request(
        request_serializer=UserEvalUpdateRequestSerializer,
        responses={
            200: DevelopDatasetMessageResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
    )
    def post(self, request, dataset_id, eval_id, *args, **kwargs):
        from tfc.ee_gates import jev_gate_for_template, turing_oss_gate_for_template

        request_data = request.validated_data
        gate = jev_gate_for_template(
            request_data.get("model"),
            request_data.get("template_id"),
            request_data.get("eval_type"),
        )
        if gate is None:
            gate = turing_oss_gate_for_template(
                request_data.get("model"),
                request_data.get("template_id"),
                request_data.get("eval_type"),
            )
        if gate is not None:
            return gate

        try:
            with transaction.atomic():
                run = request_data.get("run", False)
                save_as_template = request_data.get("save_as_template", False)
                experiment_id = request_data.get("experiment_id")
                dataset = (
                    _request_dataset_queryset(request).filter(id=dataset_id).first()
                )
                if not dataset:
                    return self._gm.not_found("Dataset not found")

                # An eval attached to an experiment is that experiment's
                # (source_id), on the experiment's own dataset or its snapshot.
                eval_queryset = _request_user_eval_metric_queryset(request, dataset_id)
                scoped_experiment = None
                if experiment_id:
                    scoped_experiment, eval_queryset = _experiment_eval_scope(
                        request, dataset, experiment_id
                    )
                    if eval_queryset is None:
                        return self._gm.not_found("Eval not found")
                eval_metric = (
                    eval_queryset.filter(id=eval_id)
                    .select_related("dataset", "template")
                    .first()
                )
                if not eval_metric:
                    return self._gm.not_found("Eval not found")
                # A re-score of an experiment's evaluation is the experiment's
                # to run. How it runs, and anything that refuses it, is
                # settled here, before anything is saved.
                owner = None
                plan = None
                if run:
                    owner = _evaluation_experiment(
                        request, dataset, eval_metric, scoped_experiment
                    )
                if owner is not None:
                    plan, refusal = _experiment_rescore_plan(
                        request, owner, eval_metric, self._gm
                    )
                    if refusal is not None:
                        return refusal
                # Validate jury mappings before any binding writes,
                # against the dataset the evaluation is on.
                from model_hub.services.jury_binding import prepare_jury_binding

                prepare_jury_binding(
                    request, eval_metric.dataset, request_data, eval_metric
                )
                if eval_metric.column_deleted:
                    return self._gm.bad_request(
                        f"{get_error_message('COLUMN_DELETED')} {eval_metric.name}"
                    )
                from model_hub.services.external_metrics import (
                    external_template_refusal,
                )

                # The template is already loaded (select_related above).
                refusal = external_template_refusal(eval_metric.template)
                if refusal:
                    return self._gm.bad_request(refusal)
                requested_kb_id = request_data.get("kb_id")
                if requested_kb_id and not knowledge_base_in_scope(
                    request, requested_kb_id
                ):
                    return self._gm.not_found("Knowledge base not found")

                requested_kb_id = request_data.get("kb_id") or eval_metric.kb_id
                if requested_kb_id and not knowledge_base_in_scope(
                    request, requested_kb_id
                ):
                    return self._gm.not_found("Knowledge base not found")

                from model_hub.services.dataset_eval_version_selection import (
                    selected_dataset_eval_version,
                )

                has_selection = "pinned_version_id" in request_data
                selected_version = None
                if has_selection:
                    accessible_template = (
                        _request_eval_template_queryset(request)
                        .filter(id=eval_metric.template_id)
                        .first()
                    )
                    if not accessible_template:
                        return self._gm.not_found("Eval template not found")
                    selected_version = selected_dataset_eval_version(
                        accessible_template, request_data["pinned_version_id"]
                    )
                    # Shared templates can contain tenant-stamped versions.
                    # The scoped dataset lookup admits legacy null-workspace
                    # datasets only through the caller's default workspace.
                    # Use that authorized scope without relabeling stored tenancy.
                    workspace_id = dataset.workspace_id
                    if workspace_id is None:
                        workspace = (
                            getattr(request, "workspace", None)
                            or get_current_workspace()
                        )
                        workspace_id = getattr(workspace, "pk", None)
                    if selected_version is not None and (
                        selected_version.organization_id
                        not in (None, dataset.organization_id)
                        or selected_version.workspace_id not in (None, workspace_id)
                    ):
                        raise ValueError("Selected version not found")
                    if save_as_template and selected_version is not None:
                        return self._gm.bad_request(
                            "Save a new template separately before selecting its version"
                        )

                from model_hub.utils.jev_templates import validate_jev_binding

                jev_error = validate_jev_binding(
                    eval_metric.template,
                    model=request_data.get("model") or eval_metric.model,
                    runtime_config=request_data.get("config") or eval_metric.config,
                )
                if jev_error is not None:
                    return jev_error

                # The knowledge base is checked before the template copy and
                # swap below, so a refusal writes nothing.
                new_kb_id = request_data.get("kb_id")
                if new_kb_id and str(new_kb_id) != str(eval_metric.kb_id or ""):
                    from model_hub.utils.eval_knowledge_base import (
                        resolve_eval_knowledge_base,
                    )

                    resolve_eval_knowledge_base(
                        new_kb_id,
                        organization=getattr(request, "organization", None),
                        workspace=getattr(request, "workspace", None),
                    )

                # Validate a requested instance name before any operation that can
                # write data. Returning from transaction.atomic() commits, so a
                # validation failure later in this method could leave side effects.
                new_name = None
                if not save_as_template:
                    requested_name = (request_data.get("name") or "").strip()
                    if requested_name and requested_name != eval_metric.name:
                        from model_hub.utils.eval_validators import validate_eval_name

                        try:
                            new_name = validate_eval_name(requested_name)
                        except ValueError as e:
                            return self._gm.bad_request(str(e))

                        if (
                            UserEvalMetric.objects.filter(
                                name=new_name,
                                organization=eval_metric.organization,
                                dataset_id=eval_metric.dataset_id,
                                deleted=False,
                            )
                            .exclude(id=eval_metric.id)
                            .exists()
                        ):
                            return self._gm.bad_request(
                                get_error_message("EVAL_NAME_EXISTS")
                            )

                dry_run = bool(request_data.get("dry_run", False))
                confirm_overwrite = request_data.get("confirm_overwrite", None)
                if dry_run or (run and confirm_overwrite is False):
                    from model_hub.services.rescore_preview import (
                        build_overwrite_confirmation_refusal,
                        build_rescore_dry_run_preview,
                        has_existing_score,
                        needs_overwrite_confirmation,
                    )

                    preview_col_source = (
                        SourceChoices.EXPERIMENT_EVALUATION.value
                        if experiment_id
                        else SourceChoices.EVALUATION.value
                    )
                    if experiment_id:
                        preview_col_ids = list(
                            Column.objects.filter(
                                source=preview_col_source,
                                source_id__endswith=f"-sourceid-{eval_id}",
                                dataset=eval_metric.dataset,
                                deleted=False,
                            ).values_list("id", flat=True)
                        )
                    else:
                        preview_col_ids = list(
                            Column.objects.filter(
                                source=preview_col_source,
                                source_id=str(eval_id),
                                dataset=eval_metric.dataset,
                                deleted=False,
                            ).values_list("id", flat=True)
                        )
                    if preview_col_ids:
                        preview_cells = list(
                            Cell.objects.filter(
                                column_id__in=preview_col_ids,
                                column__dataset=eval_metric.dataset,
                                deleted=False,
                            )
                        )
                    else:
                        preview_cells = list(
                            Cell.objects.filter(
                                column__source_id=str(eval_id),
                                column__dataset=eval_metric.dataset,
                                deleted=False,
                            )
                        )
                    if dry_run:
                        preview = build_rescore_dry_run_preview(
                            cells=preview_cells,
                            metrics=[eval_metric],
                            metric_id_by_column={
                                str(cid): str(eval_metric.id) for cid in preview_col_ids
                            },
                            experiment_id=getattr(owner, "id", None) or experiment_id,
                        )
                        return self._gm.success_response(preview)
                    if needs_overwrite_confirmation(
                        preview_cells, confirm_overwrite=confirm_overwrite
                    ):
                        existing_count = sum(
                            1 for cell in preview_cells if has_existing_score(cell)
                        )
                        return Response(
                            build_overwrite_confirmation_refusal(
                                existing_scores_count=existing_count
                            ),
                            status=status.HTTP_409_CONFLICT,
                        )

                if save_as_template:
                    template = eval_metric.template

                    # Validate name format
                    from model_hub.utils.eval_validators import validate_eval_name

                    try:
                        template_name = validate_eval_name(request_data.get("name", ""))
                    except ValueError as e:
                        return self._gm.bad_request(str(e))

                    if (
                        EvalTemplate.objects.filter(
                            name=template_name,
                            organization=getattr(request, "organization", None)
                            or request.user.organization,
                            deleted=False,
                        ).exists()
                        or EvalTemplate.no_workspace_objects.filter(
                            name=template_name,
                            owner=OwnerChoices.SYSTEM.value,
                            deleted=False,
                        ).exists()
                    ):
                        return self._gm.bad_request(
                            get_error_message("EVAL_NAME_EXISTS")
                        )

                    new_template = EvalTemplate(
                        name=template_name,
                        description=template.description,
                        config=template.config,
                        eval_tags=template.eval_tags,
                        organization=getattr(request, "organization", None)
                        or request.user.organization,
                        workspace=getattr(request, "workspace", None),
                        owner=OwnerChoices.USER.value,
                        criteria=template.criteria,
                        choices=template.choices,
                        multi_choice=template.multi_choice,
                        error_localizer_enabled=template.error_localizer_enabled,
                        output_type_normalized=template.output_type_normalized,
                        choice_scores=template.choice_scores,
                        pass_threshold=template.pass_threshold,
                    )
                    new_config = template.config
                    runtime_config = normalize_eval_runtime_config(
                        template.config, request_data.get("config", {})
                    )
                    input_config = runtime_config.get("config", {})
                    input_params = runtime_config.get("params", {})
                    for key in input_config:
                        if key in new_config.get("config", {}):
                            new_config["config"][key]["default"] = input_config[key]
                    if has_function_params_schema(new_config):
                        for key, value in input_params.items():
                            if key in new_config.get("function_params_schema", {}):
                                new_config["function_params_schema"][key]["default"] = (
                                    value
                                )
                    new_template.config = new_config
                    new_template.save()
                    # Assign the full object (not just _id) so the FK cache
                    # reflects the new template when maybe_pin_new_version
                    # reads eval_metric.template.owner below.
                    eval_metric.template = new_template
                    eval_metric.pinned_version = None
                    eval_metric.save()

                # Validate config before creating a version to avoid orphans
                new_config = request_data.get("config")
                if new_config:
                    new_config = normalize_eval_runtime_config(
                        eval_metric.template.config, new_config
                    )
                    from model_hub.utils.scoring import validate_choice_score_override

                    validate_choice_score_override(eval_metric.template, new_config)
                    # Older clients omit instance notes; only an explicit value
                    # (including an empty string) should replace them.
                    if (
                        "description" not in new_config
                        and "description" in eval_metric.config
                    ):
                        new_config["description"] = eval_metric.config["description"]
                    from model_hub.utils.eval_prompt_variables import (
                        sync_required_keys_from_prompt,
                    )

                    sync_required_keys_from_prompt(
                        new_config.get("config"),
                        mapping=new_config.get("mapping", {}),
                    )
                    from model_hub.utils.eval_validators import (
                        validate_metric_required_mapping,
                    )

                    validate_metric_required_mapping(
                        eval_metric, effective_config=new_config
                    )

                # Selecting an immutable saved version (or clearing the pin) is
                # not an instruction to create a new version. Legacy editors
                # that omit selection retain their existing save-version path.
                auto_pinned_version = None
                if has_selection:
                    eval_metric.pinned_version = selected_version
                else:
                    from model_hub.services.eval_version_pinning import (
                        maybe_pin_new_version,
                    )

                    auto_pinned_version = maybe_pin_new_version(
                        eval_metric,
                        request_data,
                        user=request.user,
                        organization=getattr(request, "organization", None)
                        or request.user.organization,
                        workspace=getattr(request, "workspace", None),
                    )

                # Update the config (already validated above)
                if new_config:
                    if "reason_column" not in new_config:
                        new_config["reason_column"] = True
                    eval_metric.config = new_config
                if has_selection:
                    try:
                        from evaluations.engine.instance import (
                            PIN_SOURCE_EXPLICIT,
                            mark_pin_source,
                        )
                    except ImportError:
                        from model_hub._compat.ext_symbols import (
                            PIN_SOURCE_EXPLICIT,
                            mark_pin_source,
                        )

                    eval_metric.config = mark_pin_source(
                        eval_metric.config,
                        PIN_SOURCE_EXPLICIT if selected_version is not None else None,
                    )
                elif auto_pinned_version is not None:
                    try:
                        from evaluations.engine.instance import (
                            PIN_SOURCE_AUTO,
                            mark_pin_source,
                        )
                    except ImportError:
                        from model_hub._compat.ext_symbols import (
                            PIN_SOURCE_AUTO,
                            mark_pin_source,
                        )

                    eval_metric.config = mark_pin_source(
                        eval_metric.config, PIN_SOURCE_AUTO
                    )
                # A pass threshold or direction sent in its own field is stored
                # only after the version is settled above, so it never saves a
                # new version, whatever config came with it.
                if "pass_threshold" in request_data:
                    eval_metric.config = self._with_pass_threshold(
                        eval_metric.config, request_data["pass_threshold"]
                    )
                if "higher_is_better" in request_data:
                    eval_metric.config = self._with_higher_is_better(
                        eval_metric.config, request_data["higher_is_better"]
                    )
                eval_metric.kb_id = request_data.get("kb_id") or eval_metric.kb_id
                if "error_localizer" in request.data:
                    eval_metric.error_localizer = self._coerce_bool(
                        request_data.get("error_localizer")
                    )
                elif (
                    isinstance(request_data.get("config"), dict)
                    and request_data["config"]
                    .get("run_config", {})
                    .get("error_localizer_enabled")
                    is not None
                ):
                    # Fallback: some callers (e.g. EvalPickerDrawer non-workbench
                    # path) nest the flag inside config.run_config instead of
                    # surfacing it at the top level.
                    eval_metric.error_localizer = bool(
                        request_data["config"]["run_config"]["error_localizer_enabled"]
                    )
                eval_metric.model = request_data.get("model") or eval_metric.model
                # Persist composite weight overrides when provided
                if request_data.get("composite_weight_overrides") is not None:
                    eval_metric.composite_weight_overrides = request_data[
                        "composite_weight_overrides"
                    ]

                # Reason-column reconciliation differs by scope:
                #  * dataset: exactly one EVALUATION column (source_id == eval_metric.id)
                #  * experiment: one EXPERIMENT_EVALUATION column per EDT, source_id
                #    "{edt_id}-{col_id}-sourceid-{metric_id}" — doing a single
                #    Column.objects.get(source_id=eval_metric.id) here crashes.
                if new_config.get("reason_column"):
                    if experiment_id:
                        # The experiment resolves in the request's
                        # organization and workspace, through its dataset.
                        experiment = (
                            scope_to_caller(
                                ExperimentsTable.objects.all(),
                                request,
                                organization_field="dataset__organization",
                                workspace_field="dataset__workspace",
                            )
                            .filter(id=experiment_id)
                            .first()
                        )
                        # Only this experiment's per-EDT columns, in the dataset
                        # it writes to (its snapshot, or its own dataset when it
                        # has none), get reason columns.
                        edt_prefixes = Q()
                        if experiment is not None:
                            for edt_id in (
                                ExperimentDatasetTable.objects.filter(
                                    Q(experiment=experiment)
                                    | Q(experiments_datasets_created=experiment)
                                )
                                .values_list("id", flat=True)
                                .distinct()
                            ):
                                edt_prefixes |= Q(source_id__startswith=f"{edt_id}-")
                        per_edt_cols = Column.objects.none()
                        if edt_prefixes:
                            per_edt_cols = Column.objects.filter(
                                edt_prefixes,
                                dataset_id=(
                                    experiment.snapshot_dataset_id
                                    or experiment.dataset_id
                                ),
                                source__in=[
                                    SourceChoices.EXPERIMENT_EVALUATION.value,
                                    SourceChoices.EXPERIMENT_EVALUATION_TAGS.value,
                                ],
                                source_id__endswith=f"-sourceid-{eval_metric.id}",
                                deleted=False,
                            )
                        http_reasons = _evaluation_scores_http_source(
                            eval_metric, experiment
                        )
                        for col in per_edt_cols:
                            reason_config = {
                                "name": f"{eval_metric.name}-{col.name}-reason",
                                "data_type": DataTypeChoices.TEXT.value,
                                "source": SourceChoices.EVALUATION_REASON.value,
                                "dataset": col.dataset,
                                "source_id": f"{col.id}-sourceid-{eval_metric.id}",
                            }
                            if http_reasons:
                                from model_hub.services.http_experiment_source import (
                                    http_source_ids,
                                )
                                from model_hub.services.http_reason_columns import (
                                    resolve_http_reason_twins,
                                )

                                if (
                                    any(
                                        col.source_id.startswith(f"{source_id}-")
                                        for source_id in http_source_ids(experiment)
                                    )
                                    and resolve_http_reason_twins(
                                        reason_config,
                                        canonical_name=f"{col.name}-reason",
                                        historical_name=reason_config["name"],
                                    )
                                    is not None
                                ):
                                    continue
                                reason_config["defaults"] = {
                                    key: reason_config.pop(key)
                                    for key in ("name", "data_type")
                                }
                                reason_config["deleted"] = False
                            Column.objects.get_or_create(**reason_config)
                        # Rebuild snapshot_dataset.column_order so new reason cols
                        # surface in the grid.
                        try:
                            from model_hub.views.experiments import (
                                _build_and_save_v2_column_order,
                            )

                            if experiment and experiment.snapshot_dataset_id:
                                _build_and_save_v2_column_order(
                                    experiment, experiment.snapshot_dataset
                                )
                        except Exception:
                            logger.exception(
                                "Failed to rebuild column_order after edit-eval"
                            )
                    else:
                        column = Column.objects.filter(
                            source_id=eval_metric.id,
                            dataset=eval_metric.dataset,
                            deleted=False,
                        ).first()
                        if not column:
                            # Column doesn't exist yet (eval was added with run=false
                            # and never run). Skip reason-column creation — it will
                            # be created when the eval actually runs for the first time.
                            pass
                        else:
                            reason_column, created = Column.objects.get_or_create(
                                name=f"{eval_metric.name}-reason",
                                data_type=DataTypeChoices.TEXT.value,
                                source=SourceChoices.EVALUATION_REASON.value,
                                dataset=eval_metric.dataset,
                                source_id=f"{column.id}-sourceid-{eval_metric.id}",
                            )
                            if created:
                                column_order = eval_metric.dataset.column_order
                                column_order.append(str(reason_column.id))
                                eval_metric.dataset.column_order = column_order
                                eval_metric.dataset.save()

                # Eval columns live under different source types depending on scope:
                # dataset evals → SourceChoices.EVALUATION
                # experiment evals → SourceChoices.EXPERIMENT_EVALUATION
                column_source = (
                    SourceChoices.EXPERIMENT_EVALUATION.value
                    if experiment_id
                    else SourceChoices.EVALUATION.value
                )
                if experiment_id:
                    corresponding_column_ids = list(
                        Column.objects.filter(
                            source=column_source,
                            source_id__endswith=f"-sourceid-{eval_id}",
                            dataset=eval_metric.dataset,
                            deleted=False,
                        ).values_list("id", flat=True)
                    )
                else:
                    corresponding_column_ids = list(
                        Column.objects.filter(
                            source=column_source,
                            source_id=str(eval_id),
                            dataset=eval_metric.dataset,
                            deleted=False,
                        ).values_list("id", flat=True)
                    )
                eval_metric.replace_column_id = (
                    corresponding_column_ids[0] if corresponding_column_ids else None
                )

                if run and not new_config:
                    from model_hub.utils.eval_validators import (
                        validate_metric_required_mapping,
                    )

                    validate_metric_required_mapping(eval_metric)

                # A dataset evaluation goes to the evaluation sweeper
                # (NOT_STARTED). An experiment's follows its plan above and
                # marks no cell here: what scores it marks its own cells.
                if run and plan is None:
                    from model_hub.services.rescore_preview import archive_cell_score

                    eval_metric.status = StatusType.NOT_STARTED.value
                    # Archive existing scores before resetting eval cells to RUNNING
                    # so earlier scores remain readable on each cell.
                    if corresponding_column_ids:
                        eval_cells = list(
                            Cell.objects.filter(
                                column_id__in=corresponding_column_ids,
                                column__dataset=eval_metric.dataset,
                                deleted=False,
                            )
                        )
                        for cell in eval_cells:
                            cell.value_infos = archive_cell_score(
                                cell,
                                eval_version_id=eval_metric.pinned_version_id,
                                metric_id=eval_metric.id,
                            )
                            cell.status = CellStatus.RUNNING.value
                        if eval_cells:
                            Cell.objects.bulk_update(
                                eval_cells, ["status", "value_infos"]
                            )
                        reason_source_ids = [
                            f"{cid}-sourceid-{eval_metric.id}"
                            for cid in corresponding_column_ids
                        ]
                        Cell.objects.filter(
                            column__source_id__in=reason_source_ids,
                            column__dataset=eval_metric.dataset,
                            deleted=False,
                        ).update(status=CellStatus.RUNNING.value)
                    else:
                        # Dataset fallback: archive and reset cells under base source_id
                        eval_cells = list(
                            Cell.objects.filter(
                                column__source_id=str(eval_id),
                                column__dataset=eval_metric.dataset,
                                deleted=False,
                            )
                        )
                        for cell in eval_cells:
                            cell.value_infos = archive_cell_score(
                                cell,
                                eval_version_id=eval_metric.pinned_version_id,
                                metric_id=eval_metric.id,
                            )
                            cell.status = CellStatus.RUNNING.value
                        if eval_cells:
                            Cell.objects.bulk_update(
                                eval_cells, ["status", "value_infos"]
                            )
                elif plan == "sweeper":
                    eval_metric.status = StatusType.EXPERIMENT_EVALUATION.value

                if new_name:
                    old_name = eval_metric.name
                    eval_metric.name = new_name

                    # The dataset eval column (and, for experiments with a
                    # base column, the base eval column on the snapshot
                    # dataset) is named exactly after the metric.
                    Column.objects.filter(
                        source=SourceChoices.EVALUATION.value,
                        source_id=str(eval_metric.id),
                        dataset=eval_metric.dataset,
                        deleted=False,
                    ).update(name=new_name)

                    if not experiment_id:
                        Column.objects.filter(
                            source=SourceChoices.EVALUATION_REASON.value,
                            source_id__endswith=f"-sourceid-{eval_metric.id}",
                            dataset=eval_metric.dataset,
                            deleted=False,
                        ).update(name=f"{new_name}-reason")
                    else:
                        # Per-EDT experiment eval columns are named
                        # "{metric}-{output column}", and every reason column
                        # starts with "{metric}-". The runners and this view
                        # look them up with get_or_create(name=...), so leaving
                        # the old prefix would spawn duplicate columns on
                        # re-run. The reason columns this view creates above
                        # are "{metric}-{eval column}-reason", which carry the
                        # metric prefix twice, so both copies are renamed.
                        old_prefix = f"{old_name}-"
                        exp_cols = list(
                            Column.objects.filter(
                                source__in=[
                                    SourceChoices.EXPERIMENT_EVALUATION.value,
                                    SourceChoices.EXPERIMENT_EVALUATION_TAGS.value,
                                    SourceChoices.EVALUATION_REASON.value,
                                ],
                                source_id__endswith=f"-sourceid-{eval_metric.id}",
                                dataset=eval_metric.dataset,
                                deleted=False,
                            )
                        )
                        old_eval_col_names = {
                            col.name
                            for col in exp_cols
                            if col.source != SourceChoices.EVALUATION_REASON.value
                        }
                        renamed = []
                        for col in exp_cols:
                            if not col.name.startswith(old_prefix):
                                continue
                            rest = col.name.removeprefix(old_prefix)
                            if (
                                col.source == SourceChoices.EVALUATION_REASON.value
                                and rest.removesuffix("-reason") in old_eval_col_names
                            ):
                                rest = f"{new_name}-{rest.removeprefix(old_prefix)}"
                            col.name = f"{new_name}-{rest}"
                            renamed.append(col)
                        if renamed:
                            Column.objects.bulk_update(renamed, ["name"])

                eval_metric.save()

            # The edit is saved. An experiment's re-score starts only now.
            if plan == "http":
                return self._gm.success_response(HTTP_SOURCE_SAVED_NOT_SCORED)
            if plan == "rerun":
                return self._hand_over_rescore(request, owner, eval_metric)
            return self._gm.success_response(EDIT_QUEUED)

        except Http404:
            return self._gm.not_found("Eval not found")
        except ValueError as e:
            return self._gm.bad_request(str(e))
        except Exception as e:
            logger.exception(
                f"Error in updating the evaluation and process it: {str(e)}"
            )
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_UPDATE_EVALUATION_AND_PROCESS")
            )


class AddUserEvalView(CreateAPIView):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    @staticmethod
    def _coerce_bool(value):
        if isinstance(value, str):
            return value.strip().lower() not in {"false", "0", "no", ""}
        return bool(value)

    @validated_request(
        request_serializer=UserEvalMutationRequestSerializer,
        responses={
            200: AddUserEvalResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
    )
    def post(self, request, dataset_id, *args, **kwargs):
        from tfc.ee_gates import jev_gate_for_template, turing_oss_gate_for_template

        request_data = request.validated_data
        gate = jev_gate_for_template(
            request_data.get("model"),
            request_data.get("template_id"),
            request_data.get("eval_type"),
        )
        if gate is None:
            gate = turing_oss_gate_for_template(
                request_data.get("model"),
                request_data.get("template_id"),
                request_data.get("eval_type"),
            )
        if gate is not None:
            return gate

        organization = (
            getattr(request, "organization", None) or request.user.organization
        )

        dataset = _request_dataset_queryset(request).filter(id=dataset_id).first()
        if not dataset:
            return self._gm.not_found("Dataset not found")

        # Validate jury mappings before any binding writes.
        from model_hub.services.jury_binding import prepare_jury_binding

        prepare_jury_binding(request, dataset, request_data)

        experiment_id = request_data.get("experiment_id")
        target_experiment = None
        if experiment_id:
            target_experiment = (
                ExperimentsTable.objects.select_related("dataset", "snapshot_dataset")
                .filter(
                    id=experiment_id,
                    dataset=dataset,
                    dataset__organization=organization,
                    deleted=False,
                )
                .first()
            )
            if not target_experiment:
                return self._gm.not_found("Experiment not found")

        serializer = UserEvalSerializer(data=request_data)
        run = request_data.get("run", False)
        save_as_template = request_data.get("save_as_template", False)
        if serializer.is_valid():
            validated_data = serializer.validated_data
            id1 = (
                target_experiment.snapshot_dataset_id or target_experiment.dataset_id
                if target_experiment is not None
                else dataset_id
            )

            template_id = validated_data.get("template_id")
            from model_hub.models.evals_metric import EXTERNAL_EVAL_TYPE
            from model_hub.services.external_metrics import EXTERNAL_TEMPLATE_REFUSAL

            # Only a template the caller may use is refused here; any other id
            # is answered below like an id that does not exist.
            if (
                _request_eval_template_queryset(request)
                .filter(id=template_id, eval_type=EXTERNAL_EVAL_TYPE)
                .exists()
            ):
                return self._gm.bad_request(EXTERNAL_TEMPLATE_REFUSAL)
            template = (
                _request_eval_template_queryset(request).filter(id=template_id).first()
            )
            if not template:
                return self._gm.not_found("Eval template not found")
            from model_hub.services.dataset_eval_version_selection import (
                selected_dataset_eval_version,
            )

            try:
                selected_version = selected_dataset_eval_version(
                    template, request_data.get("pinned_version_id")
                )
            except ValueError as exc:
                return self._gm.bad_request(str(exc))
            if save_as_template and selected_version is not None:
                return self._gm.bad_request(
                    "Save a new template separately before selecting its version"
                )
            kb_id = validated_data.get("kb_id", None)
            if kb_id and not knowledge_base_in_scope(request, kb_id):
                return self._gm.not_found("Knowledge base not found")
            if save_as_template:
                try:
                    if (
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
                        return self._gm.bad_request(
                            get_error_message("EVAL_NAME_EXISTS")
                        )

                    template = (
                        _request_eval_template_queryset(request)
                        .filter(id=validated_data.get("template_id"))
                        .first()
                    )
                    if not template:
                        return self._gm.not_found("Eval template not found")
                    new_template = EvalTemplate(
                        name=validated_data.get("name"),
                        description=template.description,
                        config=template.config,
                        eval_tags=template.eval_tags,
                        organization=getattr(request, "organization", None)
                        or request.user.organization,
                        workspace=getattr(request, "workspace", None),
                        owner=OwnerChoices.USER.value,
                        criteria=template.criteria,
                        choices=template.choices,
                        multi_choice=template.multi_choice,
                        error_localizer_enabled=template.error_localizer_enabled,
                        output_type_normalized=template.output_type_normalized,
                        choice_scores=template.choice_scores,
                        pass_threshold=template.pass_threshold,
                    )
                    new_config = template.config
                    runtime_config = normalize_eval_runtime_config(
                        template.config, validated_data.get("config", {})
                    )
                    input_config = runtime_config.get("config", {})
                    input_params = runtime_config.get("params", {})
                    for key in input_config:
                        if key in new_config.get("config", {}):
                            new_config["config"][key]["default"] = input_config[key]
                    if has_function_params_schema(new_config):
                        for key, value in input_params.items():
                            if key in new_config.get("function_params_schema", {}):
                                new_config["function_params_schema"][key]["default"] = (
                                    value
                                )
                    new_template.config = new_config
                    new_template.save()
                    template_id = new_template.id
                except ValidationError as e:
                    return self._gm.bad_request(", ".join(e.messages))
                except ValueError as e:
                    return self._gm.bad_request(str(e))
                except Exception:
                    logger.exception("Error creating template")
                    return self._gm.bad_request(
                        get_error_message("FAILED_TO_CREATE_TEMPLATE")
                    )

            template = (
                _request_eval_template_queryset(request).filter(id=template_id).first()
            )
            if not template:
                return self._gm.not_found("Eval template not found")
            from model_hub.utils.jev_templates import validate_jev_binding

            jev_error = validate_jev_binding(
                template,
                model=validated_data.get("model"),
                runtime_config=validated_data.get("config"),
            )
            if jev_error is not None:
                return jev_error

            # Inherit template-level enablement unless caller explicitly overrides.
            if "error_localizer" in request.data:
                error_localizer = self._coerce_bool(
                    request_data.get("error_localizer", False)
                )
            else:
                error_localizer = bool(
                    getattr(template, "error_localizer_enabled", False)
                )

            # Validate required mapping keys. System evals stay strict —
            # every required key must be mapped. Custom evals allow
            # partial mappings; the shared validator at run time decides
            # whether to fail (all empty) or run with a warning. Composite
            # parents are always strict because their required keys live on
            # child templates, not on the parent config.
            from model_hub.utils.eval_validators import (
                get_required_mapping_keys_for_template,
                validate_required_key_mapping,
            )

            mapping = validated_data.get("config", {}).get("mapping", {})
            required_keys = get_required_mapping_keys_for_template(template)
            is_composite_eval = (
                getattr(template, "template_type", "single") == "composite"
            )
            is_user_custom_eval = bool(
                template.config and template.config.get("custom_eval", False)
            )
            if is_composite_eval or not is_user_custom_eval:
                missing_keys = validate_required_key_mapping(mapping, required_keys)
                if missing_keys:
                    return self._gm.bad_request(
                        f"Missing required mapping keys: {', '.join(missing_keys)}"
                    )

            try:
                validated_data["config"] = normalize_eval_runtime_config(
                    template.config, validated_data.get("config", {})
                )
                from model_hub.utils.scoring import validate_choice_score_override

                validate_choice_score_override(template, validated_data["config"])
            except ValueError as e:
                return self._gm.bad_request(str(e))

            # Default reason_column to True for single-eval creation so the
            # paired EVALUATION_REASON column is always materialized (matches
            # the composite / eval-group flow which hardcodes True).
            if "reason_column" not in validated_data["config"]:
                validated_data["config"]["reason_column"] = True
            if selected_version is not None:
                try:
                    from evaluations.engine.instance import (
                        PIN_SOURCE_EXPLICIT,
                        mark_pin_source,
                    )
                except ImportError:
                    from model_hub._compat.ext_symbols import (
                        PIN_SOURCE_EXPLICIT,
                        mark_pin_source,
                    )

                validated_data["config"] = mark_pin_source(
                    validated_data["config"], PIN_SOURCE_EXPLICIT
                )

            user_eval_metric = UserEvalMetric.objects.create(
                name=validated_data.get("name"),
                organization=organization,
                workspace=getattr(request, "workspace", None),
                dataset_id=id1,
                template_id=template_id,
                pinned_version=selected_version,
                config=validated_data.get("config"),
                status=(
                    StatusType.EXPERIMENT_EVALUATION.value
                    if target_experiment is not None
                    else (
                        StatusType.NOT_STARTED.value
                        if run
                        else StatusType.INACTIVE.value
                    )
                ),
                source_id=(
                    str(target_experiment.id) if target_experiment is not None else ""
                ),
                error_localizer=error_localizer,
                kb_id=kb_id,
                user=request.user,
                model=validated_data.get("model", ModelChoices.TURING_LARGE.value),
                composite_weight_overrides=validated_data.get(
                    "composite_weight_overrides"
                ),
            )

            column_id = None
            if target_experiment is not None:
                target_experiment.user_eval_template_ids.add(user_eval_metric)
                if run:
                    from model_hub.views.experiment_runner import ExperimentRunner
                    from model_hub.views.experiments import (
                        _build_and_save_v2_column_order,
                    )

                    target_experiment.status = StatusType.RUNNING.value
                    target_experiment.save(update_fields=["status"])
                    experiment_runner = ExperimentRunner(
                        experiment_id=target_experiment.id
                    )
                    experiment_runner.load_experiment()
                    experiment_runner.empty_or_create_evals_column(
                        eval_template_ids=[str(user_eval_metric.id)]
                    )
                    if target_experiment.snapshot_dataset_id:
                        _build_and_save_v2_column_order(
                            target_experiment, target_experiment.snapshot_dataset
                        )
                    try:
                        from tfc.temporal.experiments import (
                            start_experiment_v2_workflow,
                        )

                        start_experiment_v2_workflow(
                            experiment_id=str(target_experiment.id),
                            rerun_eval_template_ids=[str(user_eval_metric.id)],
                        )
                    except Exception as wf_err:  # noqa: BLE001 — best-effort Temporal dispatch boundary
                        logger.exception(
                            "Failed to start eval workflow for add_user_eval with experiment_id",
                            experiment_id=str(target_experiment.id),
                            error=str(wf_err),
                        )
            elif run:
                with transaction.atomic():
                    # Use no_workspace_objects manager to avoid the outer join issue with select_for_update
                    dataset = Dataset.no_workspace_objects.select_for_update().get(
                        id=id1
                    )
                    data_type = infer_eval_result_column_data_type(template)
                    # Preserve saved aggregation on add-and-run.
                    from model_hub.services.jury_versions import jury_result_column_type

                    data_type = jury_result_column_type(user_eval_metric, data_type)

                    column = Column.objects.create(
                        name=validated_data.get("name"),
                        data_type=data_type,
                        source=SourceChoices.EVALUATION.value,
                        dataset=dataset,
                        source_id=user_eval_metric.id,
                    )
                    column_id = str(column.id)
                    column_order = dataset.column_order
                    column_order.append(str(column.id))
                    dataset.column_order = column_order
                    dataset.save()
                    if validated_data.get("config").get("reason_column"):
                        reason_column, created = Column.objects.get_or_create(
                            name=f"{user_eval_metric.name}-reason",
                            data_type=DataTypeChoices.TEXT.value,
                            source=SourceChoices.EVALUATION_REASON.value,
                            dataset=dataset,
                            source_id=f"{column.id}-sourceid-{user_eval_metric.id}",
                        )
                        column_order.append(str(reason_column.id))
                        dataset.column_order = column_order
                        dataset.save()

            return self._gm.success_response(
                {
                    "id": str(user_eval_metric.id),
                    "column_id": column_id,
                }
            )
        return self._gm.bad_request(parse_serialized_errors(serializer))


class UserEvalStatusView(APIView):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    @validated_request(
        responses={
            200: UserEvalStatusResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
    )
    def get(self, request, dataset_id, user_eval_id, *args, **kwargs):
        dataset = _request_dataset_queryset(request).filter(id=dataset_id).first()
        if not dataset:
            return self._gm.not_found("Dataset not found")

        eval_metric = (
            _request_user_eval_metric_queryset(request, dataset.id)
            .filter(id=user_eval_id)
            .first()
        )
        if not eval_metric:
            return self._gm.not_found("Eval not found")

        eval_column_ids = list(
            Column.no_workspace_objects.filter(
                dataset=dataset,
                source=SourceChoices.EVALUATION.value,
                source_id=str(eval_metric.id),
                deleted=False,
            ).values_list("id", flat=True)
        )

        # The runner changes the eval's status with .update() and
        # save(update_fields=["status"]), which do not move its updated_at, so
        # the newest result cell change counts too.
        last_cell_update = None
        cells = {
            "total": 0,
            CellStatus.PASS.value: 0,
            CellStatus.ERROR.value: 0,
            CellStatus.RUNNING.value: 0,
        }
        if eval_column_ids:
            cell_counts = Cell.no_workspace_objects.filter(
                Q(dataset=dataset) | Q(dataset__isnull=True),
                column_id__in=eval_column_ids,
                column__dataset=dataset,
                column__deleted=False,
                row__dataset=dataset,
                row__deleted=False,
                deleted=False,
            ).aggregate(
                total=Count("id"),
                pass_count=Count("id", filter=Q(status=CellStatus.PASS.value)),
                error_count=Count("id", filter=Q(status=CellStatus.ERROR.value)),
                running_count=Count("id", filter=Q(status=CellStatus.RUNNING.value)),
                last_cell_update=Max("updated_at"),
            )
            last_cell_update = cell_counts["last_cell_update"]
            cells = {
                "total": cell_counts["total"] or 0,
                CellStatus.PASS.value: cell_counts["pass_count"] or 0,
                CellStatus.ERROR.value: cell_counts["error_count"] or 0,
                CellStatus.RUNNING.value: cell_counts["running_count"] or 0,
            }

        updated_at = max(
            (t for t in (eval_metric.updated_at, last_cell_update) if t),
            default=None,
        )
        return self._gm.success_response(
            {
                "status": eval_metric.status,
                "cells": cells,
                "updated_at": updated_at.isoformat() if updated_at else None,
            }
        )


class DatasetColumnRunsStatusView(APIView):
    """Lightweight status route for dataset column runs (prompt, eval, dynamic).

    Allows SDK/CLI clients to wait for column runs without paging dataset rows.
    Uses a single bounded SQL GROUP BY aggregation over cell statuses (#4178).
    """

    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    MAX_COLUMN_IDS = 100
    MAX_RETURNED_COLUMNS = 200

    PROMPT_SOURCES = (SourceChoices.RUN_PROMPT.value,)
    EVAL_SOURCES = (
        SourceChoices.EVALUATION.value,
        SourceChoices.EXPERIMENT_EVALUATION.value,
    )
    DYNAMIC_SOURCES = (
        SourceChoices.EXTRACTED_JSON.value,
        SourceChoices.CLASSIFICATION.value,
        SourceChoices.EXTRACTED_ENTITIES.value,
        SourceChoices.API_CALL.value,
        SourceChoices.PYTHON_CODE.value,
        SourceChoices.VECTOR_DB.value,
        SourceChoices.CONDITIONAL.value,
    )

    RUNNING_STATUSES = {
        StatusType.RUNNING.value,
        StatusType.QUEUED.value,
        StatusType.PROCESSING.value,
        StatusType.NOT_STARTED.value,
        StatusType.EXPERIMENT_EVALUATION.value,
        StatusType.OPTIMIZATION_EVALUATION.value,
    }
    FAILED_STATUSES = {
        StatusType.FAILED.value,
        StatusType.ERROR.value,
        StatusType.CANCELLED.value,
    }

    @validated_request(
        query_serializer=DatasetColumnRunsStatusQuerySerializer,
        responses={
            200: DatasetColumnRunsStatusResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
    )
    def get(self, request, dataset_id, *args, **kwargs):
        dataset = _request_dataset_queryset(request).filter(id=dataset_id).first()
        if not dataset:
            return self._gm.not_found("Dataset not found")

        query_data = request.validated_query_data
        source_filter = query_data.get("source", "all")
        raw_column_ids = (query_data.get("column_ids") or "").strip()

        requested_column_ids: list[uuid.UUID] = []
        if raw_column_ids:
            parts = [part.strip() for part in raw_column_ids.split(",") if part.strip()]
            if len(parts) > self.MAX_COLUMN_IDS:
                return self._gm.bad_request(
                    f"At most {self.MAX_COLUMN_IDS} column_ids may be requested at once."
                )
            for part in parts:
                try:
                    requested_column_ids.append(uuid.UUID(part))
                except ValueError:
                    return self._gm.bad_request(f"Invalid column_id: {part}")

        allowed_sources: tuple[str, ...]
        if source_filter == "prompt":
            allowed_sources = self.PROMPT_SOURCES
        elif source_filter == "eval":
            allowed_sources = self.EVAL_SOURCES
        elif source_filter == "dynamic":
            allowed_sources = self.DYNAMIC_SOURCES
        else:
            allowed_sources = (
                self.PROMPT_SOURCES + self.EVAL_SOURCES + self.DYNAMIC_SOURCES
            )

        columns_qs = Column.objects.filter(
            dataset=dataset,
            deleted=False,
            source__in=allowed_sources,
        ).only("id", "name", "source", "source_id", "status")
        if requested_column_ids:
            columns_qs = columns_qs.filter(id__in=requested_column_ids)

        columns = list(
            columns_qs.order_by("created_at", "id")[: self.MAX_RETURNED_COLUMNS]
        )
        col_ids = [col.id for col in columns]

        prompt_source_uuids: list[uuid.UUID] = []
        eval_source_uuids: list[uuid.UUID] = []
        for col in columns:
            if not col.source_id:
                continue
            try:
                parsed_source_id = uuid.UUID(str(col.source_id))
            except ValueError:
                continue
            if col.source in self.PROMPT_SOURCES:
                prompt_source_uuids.append(parsed_source_id)
            elif col.source in self.EVAL_SOURCES:
                eval_source_uuids.append(parsed_source_id)

        prompt_statuses: dict[str, str] = {}
        if prompt_source_uuids:
            for row in RunPrompter.objects.filter(
                id__in=prompt_source_uuids, deleted=False
            ).values("id", "status"):
                prompt_statuses[str(row["id"])] = str(row["status"] or "")

        eval_statuses: dict[str, str] = {}
        if eval_source_uuids:
            for row in UserEvalMetric.objects.filter(
                id__in=eval_source_uuids, deleted=False
            ).values("id", "status"):
                eval_statuses[str(row["id"])] = str(row["status"] or "")

        cell_counts: dict[uuid.UUID, dict[str, int]] = defaultdict(
            lambda: {
                "total": 0,
                "completed": 0,
                "running": 0,
                "failed": 0,
                "pending": 0,
            }
        )
        if col_ids:
            for agg in (
                Cell.objects.filter(column_id__in=col_ids, deleted=False)
                .values("column_id", "status")
                .annotate(count=Count("id"))
            ):
                bucket = cell_counts[agg["column_id"]]
                cnt = int(agg["count"])
                bucket["total"] += cnt
                cell_status = agg["status"]
                if cell_status == CellStatus.PASS.value:
                    bucket["completed"] += cnt
                elif cell_status == CellStatus.RUNNING.value:
                    bucket["running"] += cnt
                elif cell_status == CellStatus.ERROR.value:
                    bucket["failed"] += cnt
                else:
                    bucket["pending"] += cnt

        column_items: list[dict[str, Any]] = []
        running_columns = 0
        completed_columns = 0
        failed_columns = 0

        for col in columns:
            source_id_str = str(col.source_id) if col.source_id else None
            effective_status = str(col.status or "")
            if col.source in self.PROMPT_SOURCES and source_id_str in prompt_statuses:
                effective_status = prompt_statuses[source_id_str]
            elif col.source in self.EVAL_SOURCES and source_id_str in eval_statuses:
                effective_status = eval_statuses[source_id_str]

            counts = cell_counts[col.id]
            if not effective_status:
                if counts["running"] > 0 or counts["pending"] > 0:
                    effective_status = StatusType.RUNNING.value
                elif counts["failed"] > 0 and counts["completed"] == 0:
                    effective_status = StatusType.FAILED.value
                elif counts["total"] > 0:
                    effective_status = StatusType.COMPLETED.value
                else:
                    effective_status = StatusType.NOT_STARTED.value

            if effective_status in self.RUNNING_STATUSES or counts["running"] > 0:
                running_columns += 1
            elif effective_status in self.FAILED_STATUSES:
                failed_columns += 1
            else:
                completed_columns += 1

            column_items.append(
                {
                    "column_id": str(col.id),
                    "name": col.name,
                    "source": col.source,
                    "source_id": source_id_str,
                    "status": effective_status,
                    "total_cells": counts["total"],
                    "completed_cells": counts["completed"],
                    "running_cells": counts["running"],
                    "failed_cells": counts["failed"],
                    "pending_cells": counts["pending"],
                }
            )

        if not column_items:
            overall_status = StatusType.NOT_STARTED.value
        elif running_columns > 0:
            overall_status = StatusType.RUNNING.value
        elif failed_columns > 0 and completed_columns == 0:
            overall_status = StatusType.FAILED.value
        elif failed_columns > 0:
            overall_status = StatusType.PARTIAL_COMPLETED.value
        else:
            overall_status = StatusType.COMPLETED.value

        return self._gm.success_response(
            {
                "dataset_id": str(dataset.id),
                "status": overall_status,
                "total_columns": len(column_items),
                "running_columns": running_columns,
                "completed_columns": completed_columns,
                "failed_columns": failed_columns,
                "columns": column_items,
            }
        )


class StopUserEvalView(APIView):
    """POST /develops/<dataset_id>/stop_user_eval/<eval_id>/
    Stops a running evaluation by setting its status to Completed.

    Accepts optional experiment_id in the body. When present, the eval is
    looked up via source_id=experiment_id (experiment-scoped UserEvalMetric)
    and cells are updated across both base columns (source_id=eval_id) and
    per-EDT columns (source_id ending with `-sourceid-{eval_id}`).
    """

    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    @validated_request(
        request_serializer=StopUserEvalRequestSerializer,
        responses={
            200: DevelopDatasetMessageResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
    )
    def post(self, request, dataset_id, eval_id, *args, **kwargs):
        try:
            experiment_id = request.validated_data.get("experiment_id")
            dataset = _request_dataset_queryset(request).filter(id=dataset_id).first()
            if not dataset:
                return self._gm.not_found("Dataset not found")

            eval_queryset = _request_user_eval_metric_queryset(request, dataset_id)
            if experiment_id:
                _, eval_queryset = _experiment_eval_scope(
                    request, dataset, experiment_id
                )
                if eval_queryset is None:
                    return self._gm.not_found("Eval not found")
            eval_metric = (
                eval_queryset.filter(id=eval_id)
                .select_related("dataset", "template")
                .first()
            )
            if not eval_metric:
                return self._gm.not_found("Eval not found")

            if eval_metric.status in (
                StatusType.RUNNING.value,
                StatusType.NOT_STARTED.value,
                StatusType.EXPERIMENT_EVALUATION.value,
            ):
                # Signal any in-flight workers to stop at the next row.
                # The runner polls evaluation_tracker.should_cancel per row
                # (see model_hub/tasks/user_evaluation.py:144-147).
                try:
                    from tfc.utils.distributed_state import evaluation_tracker

                    evaluation_tracker.request_cancel(
                        eval_metric.id, reason="user_stopped"
                    )
                except Exception as cancel_err:
                    logger.warning(
                        f"Failed to request cancel for eval {eval_id}: {cancel_err}"
                    )

                # Mark the eval as Error so list/sidebar show the failure
                # state alongside the per-cell error reason.
                now = timezone.now()
                eval_metric.status = StatusType.ERROR.value
                UserEvalMetric.objects.filter(id=eval_metric.id).update(
                    status=StatusType.ERROR.value,
                    updated_at=now,
                )

                # Flip running cells (eval + paired reason) to ERROR so the
                # UI doesn't leave a loading skeleton next to a stopped eval.
                from model_hub.utils.eval_cell_status import (
                    mark_eval_cells_stopped,
                )

                mark_eval_cells_stopped(
                    eval_metric, reason="Evaluation stopped by user"
                )

                # Experiment-scoped stop: if this was the only eval keeping
                # the experiment in RUNNING, flip it to COMPLETED so the UI
                # reflects reality. See services/experiment_utils.py.
                if experiment_id:
                    from model_hub.services.experiment_utils import (
                        maybe_complete_experiment_after_eval_stop,
                    )

                    maybe_complete_experiment_after_eval_stop(
                        experiment_id,
                        experiments=scope_to_caller(
                            ExperimentsTable.objects.all(),
                            request,
                            organization_field="dataset__organization",
                            workspace_field="dataset__workspace",
                        ),
                    )

            return self._gm.success_response("User evaluation stopped")
        except Exception as e:
            logger.exception(f"Error stopping eval: {e}")
            return self._gm.bad_request(str(e))


class PreviewRunEvalView(APIView):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    @validated_request(
        request_serializer=PreviewRunEvalRequestSerializer,
        responses={200: EvalPreviewResponseSerializer, **MODEL_HUB_ERROR_RESPONSES},
    )
    def post(self, request, dataset_id, *args, **kwargs):
        from tfc.ee_gates import ee_model_gate_for_template

        request_data = request.validated_data
        # Gated like the dataset run (AddUserEvalView): an unknown or
        # unlicensed model is one 400/402, not an error on every previewed row.
        gate = ee_model_gate_for_template(
            request_data.get("model"),
            template_id=request_data.get("template_id"),
            eval_type=request_data.get("eval_type"),
        )
        if gate is not None:
            return gate

        try:
            config = request_data.get("config")
            if not config:
                return self._gm.bad_request("config is required")
            if "mapping" not in config:
                return self._gm.bad_request("mapping is required in config")
            template_id = str(request_data.get("template_id"))
            model = request_data.get("model", ModelChoices.TURING_LARGE.value)
            call_type = config["mapping"].get("call_type", None)
            sdk_uuid = request_data.get("sdk_uuid", None)
            dataset = _request_dataset_queryset(request).filter(id=dataset_id).first()
            if not dataset:
                return self._gm.not_found("Dataset not found")

            protect = False
            # Get protect_flash parameter from request (defaults to False)
            protect_flash = request_data.get("protect_flash", False)
            is_only_eval = True
            if call_type:
                if call_type == "protect":
                    protect = True
                    is_only_eval = False
                elif call_type == "protect_flash":
                    protect_flash = True
                    is_only_eval = False
            # Get dataset and selected rows
            rows = Row.objects.filter(dataset=dataset, deleted=False).order_by("order")[
                :3
            ]

            source = dataset.source

            # get eval template of this eval metric
            eval_template = (
                _request_eval_template_queryset(request).filter(id=template_id).first()
            )
            if not eval_template:
                return self._gm.not_found("Eval template not found")

            resolved_version = None
            from evaluations.engine import instance as eval_instance_module
            from evaluations.engine.version_switch import build_from_version_enabled
            from model_hub.services.eval_template_as_of import template_as_of_version

            if build_from_version_enabled():
                org_for_resolve = getattr(request, "organization", None) or getattr(
                    request.user, "organization", None
                )
                resolved_version = eval_instance_module.resolve_version(
                    eval_template, organization=org_for_resolve
                )
                eval_template = template_as_of_version(eval_template, resolved_version)

            from model_hub.utils.jev_templates import validate_jev_binding

            jev_error = validate_jev_binding(
                eval_template, model=model, runtime_config=config
            )
            if jev_error is not None:
                return jev_error

            eval_class = globals().get(eval_template.config.get("eval_type_id"))

            responses = []
            # Run the evaluation and get the result

            mappings = config.get("mapping")

            self.futureagi_eval = (
                True
                if eval_template.config.get("eval_type_id") in FUTUREAGI_EVAL_TYPES
                else False
            )

            eval_id = eval_template.config.get("eval_type_id")

            from model_hub.utils.feedback_run_scope import (
                STARTED_BY_PERSON,
                feedback_workspace_for_run,
            )

            # Feedback follows the workspace the person started the preview in;
            # a dataset with no workspace only from the default workspace.
            started_in = getattr(request, "workspace", None) or get_current_workspace()
            runner = EvaluationRunner(
                user_eval_metric_id=None,
                standalone_eval_type_id=eval_id,
                is_only_eval=is_only_eval,
                format_output=True,
                futureagi_eval=self.futureagi_eval,
                # The server sets the recorded usage source; the request's
                # "source" field is accepted but not used.
                source=DATASET_EVALUATION_SOURCE,
                source_id=template_id,
                protect=protect,
                protect_flash=protect_flash,
                sdk_uuid=sdk_uuid,
                organization_id=dataset.organization_id,
                workspace_id=dataset.workspace_id,
                feedback_workspace_id=feedback_workspace_for_run(
                    dataset.organization_id,
                    dataset.workspace_id,
                    started_by=STARTED_BY_PERSON,
                    workspace_id=getattr(started_in, "id", None),
                ),
            )
            runner._resolved_version = resolved_version
            runner.eval_template = eval_template
            runtime_config = normalize_eval_runtime_config(eval_template.config, config)
            # No save here: the request's Choices override is checked before
            # the preview applies it.
            from model_hub.utils.scoring import (
                ChoiceScoreOverrideError,
                validate_choice_score_override,
            )

            try:
                validate_choice_score_override(eval_template, runtime_config)
            except ChoiceScoreOverrideError as e:
                return self._gm.bad_request(str(e))
            data_config = runtime_config.get("config")

            run_prompt_column = eval_template.config.get("run_prompt_column", False)

            if source != DatasetSourceChoices.SDK.value:
                rows = rows[:3]

            # Wrap function with OTel context propagation for thread safety
            wrapped_process_eval = wrap_for_thread(process_eval_for_single_row)

            futures = []
            with ThreadPoolExecutor(max_workers=10) as executor:
                for row in rows:
                    future = executor.submit(
                        wrapped_process_eval,
                        runner,
                        request.user,
                        row,
                        mappings,
                        data_config,
                        run_prompt_column,
                        eval_class,
                        eval_template,
                        self.futureagi_eval,
                        source,
                        dataset_id,
                        model,
                        runtime_config,
                        organization=_request_organization(request),
                    )
                    futures.append(future)

                for future in futures:
                    response = future.result()
                    responses.append(response)

            return self._gm.success_response({"responses": responses})

        except Exception as e:
            logger.exception(f"Error in preview the evaluation: {str(e)}")
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_PREVIEW_EVAL")
            )


class GetProviderStatusView(APIView):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]
    # parser_classes = (MultiPartParser, FormParser, JSONParser)

    @swagger_auto_schema(
        responses={200: ProviderStatusResponseSerializer, **MODEL_HUB_ERROR_RESPONSES}
    )
    def get(self, request, *args, **kwargs):
        try:
            # Get all providers from choices
            providers = LiteLlmModelProvider.get_choices()

            # Get existing API keys for the caller's readable workspace scope
            organization = _request_organization(request)
            if organization is None:
                existing_keys = ApiKey.objects.none()
            else:
                existing_keys = limit_to_readable_workspace(
                    ApiKey.objects.filter(organization=organization),
                    request,
                    organization=organization,
                )

            # Create a dictionary for quick lookup of actual keys. A stored key
            # that holds a reference (such as os.environ/... or oidc/...)
            # instead of a literal value carries the refusal's sentence
            # (configuration_error) and a mask that shows nothing of it.
            existing_keys_dict = {
                key.provider: {
                    "id": str(key.id),
                    "masked_key": key.masked_actual_key,
                    # When the provider last rejected the saved key; None once
                    # it is accepted again or replaced. No key material.
                    "auth_failed_at": key.auth_failed_at,
                    "configuration_error": getattr(key, "configuration_error", None),
                }
                for key in sorted(
                    existing_keys, key=lambda row: row.workspace_id is not None
                )
            }
            from model_hub.services.gateway_provider_keys import (
                get_gateway_provider_summaries,
            )

            workspace = getattr(request, "workspace", None)
            gateway_keys = get_gateway_provider_summaries(
                getattr(organization, "id", organization),
                workspace_id=getattr(workspace, "id", None),
            )
            for gw_provider, gw_summary in gateway_keys.items():
                if gw_provider not in existing_keys_dict:
                    existing_keys_dict[gw_provider] = gw_summary

            # Format response with provider status
            provider_status = []
            for provider_id, display_name in providers:
                if (
                    provider_id == LiteLlmModelProvider.PALM.value
                    and provider_id not in existing_keys_dict
                ):
                    continue
                key_info = existing_keys_dict.get(provider_id, {})
                provider_status.append(
                    {
                        "provider": provider_id,
                        "display_name": display_name,
                        "has_key": provider_id in existing_keys_dict,
                        "masked_key": key_info.get("masked_key"),
                        "logo_url": ProviderLogoUrls.get_url_by_provider(provider_id),
                        "type": (
                            "json"
                            if any(
                                provider_id.startswith(json_provider)
                                for json_provider in PROVIDERS_WITH_JSON
                            )
                            else "text"
                        ),
                        "id": key_info.get("id"),
                        "auth_failed_at": key_info.get("auth_failed_at"),
                        "configuration_error": key_info.get("configuration_error"),
                    }
                )

            return self._gm.success_response({"providers": provider_status})

        except Exception as e:
            logger.exception(f"Error in fetching the provider's status: {str(e)}")
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_GET_PROVIDER_STATUS")
            )


class GetHuggingFaceDatasetListView(APIView):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]
    parser_classes = (MultiPartParser, FormParser, JSONParser)

    @validated_request(
        request_serializer=HuggingFaceDatasetListRequestSerializer,
        responses={
            200: HuggingFaceDatasetListResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
    )
    def post(self, request, *args, **kwargs):
        try:
            request_data = request.validated_data
            search_query = request_data.get("search_query", "")

            filter_params = request_data.get("filter_params", {})
            try:
                parsed_filters = parse_huggingface_filter_params(filter_params)
            except Exception:
                logger.exception("Error parsing huggingface filter params")
                parsed_filters = {}

            from huggingface_hub.constants import ENDPOINT

            API_URL = f"{ENDPOINT}/datasets-json"

            try:
                if search_query:
                    # Search for datasets with user query
                    query_params = {"search": search_query, **parsed_filters}
                else:
                    query_params = {**parsed_filters}

                response = requests.get(API_URL, params=query_params, timeout=30)
                if response.status_code != 200:
                    logger.error(
                        f"huggingface: Error from huggingface api: {response.status_code}, {response.text}"
                    )
                    return self._gm.bad_request(
                        get_error_message("FAILED_TO_FETCH_DATASETS")
                    )

                datasets = response.json()["datasets"]

                formatted_datasets = catalog_page(
                    datasets, curated_first=request_data["curated_first"]
                )

                return self._gm.success_response(
                    {
                        "message": "Datasets retrieved successfully",
                        "total_datasets": response.json()["numTotalItems"],
                        "datasets": formatted_datasets,
                    }
                )

            except Exception as e:
                logger.exception(
                    f"huggingface: Error in loading the dataset from huggingface: {str(e)}"
                )
                return self._gm.internal_server_error_response(
                    f"Failed to fetch datasets list: {get_error_message('FAILED_TO_LOAD_DATASET_FROM_HUGGINGFACE')}"
                )

        except Exception as e:
            logger.exception(
                f"huggingface: Error in loading the dataset from huggingface: {str(e)}"
            )
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_LOAD_DATASET_FROM_HUGGINGFACE")
            )


def parse_huggingface_filter_params(filter_params):
    parsed_filters = {}

    modalities_filters = filter_params.get("modalities", [])
    modalities_filters_str = ""
    if modalities_filters and len(modalities_filters) > 0:
        possible_filters = [
            "3d",
            "timeseries",
            "audio",
            "geospatial",
            "text",
            "image",
            "tabular",
            "video",
        ]
        query = None

        for filter in modalities_filters:
            if filter in possible_filters:
                if query is None:
                    query = f"modality:{filter}"
                else:
                    query = query + "," + f"modality:{filter}"

        if query is not None:
            if modalities_filters_str == "":
                modalities_filters_str = query
            else:
                modalities_filters_str = modalities_filters_str + "," + query

    format_filters = filter_params.get("format", None)
    parsed_format_str = ""
    if format_filters and len(format_filters) > 0:
        possible_filters = [
            "csv",
            "json",
            "parquet",
            "imagefolder",
            "audiofolder",
            "webdataset",
            "arrow",
            "text",
        ]
        query = None

        for filter in format_filters:
            if filter in possible_filters:
                if query is None:
                    query = f"format:{filter}"
                else:
                    query = query + "," + f"format:{filter}"

        if query is not None:
            if parsed_format_str == "":
                parsed_format_str = query
            else:
                parsed_format_str = parsed_format_str + "," + query

    language_filters = filter_params.get("language", None)
    parsed_language_str = ""
    if language_filters and len(language_filters) > 0:
        possible_filters = []
        query = None

        for filter in language_filters:
            if filter in possible_filters:
                if query is None:
                    query = f"language:{filter}"
                else:
                    query = query + "," + f"language:{filter}"

        if query is not None:
            if parsed_language_str == "":
                parsed_language_str = query
            else:
                parsed_language_str = parsed_language_str + "," + query

    libraries_filters = filter_params.get("libraries", None)
    parsed_libraries_str = ""
    if libraries_filters and len(libraries_filters) > 0:
        possible_filters = []
        query = None

        for filter in libraries_filters:
            if filter in possible_filters:
                if query is None:
                    query = f"library:{filter}"
                else:
                    query = query + "," + f"library:{filter}"

        if query is not None:
            if parsed_libraries_str == "":
                parsed_libraries_str = query
            else:
                parsed_libraries_str = parsed_libraries_str + "," + query

    license_filters = filter_params.get("license", None)
    task_filter = filter_params.get("task_categories", None)
    sort_filters = filter_params.get("sort", None)
    size_categories = filter_params.get("size_categories", None)

    if license_filters:
        parsed_filters["license"] = f"license:{license_filters}"
    if parsed_language_str:
        parsed_filters["language"] = parsed_language_str
    if size_categories:
        parsed_filters["size_categories"] = size_categories
    if task_filter:
        parsed_filters["task_categories"] = f"task_categories:{task_filter}"
    if parsed_format_str:
        parsed_filters["format"] = parsed_format_str
    if modalities_filters_str:
        parsed_filters["modality"] = modalities_filters_str

    parsed_filters["sort"] = sort_filters if sort_filters else "trending"

    page_number = filter_params.get("page_number", None)
    if page_number:
        parsed_filters["p"] = page_number
    parsed_filters["withCount"] = True
    return parsed_filters


class GetHuggingFaceDatasetDetailView(APIView):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]
    parser_classes = (MultiPartParser, FormParser, JSONParser)

    @validated_request(
        request_serializer=HuggingFaceDatasetDetailRequestSerializer,
        responses={
            200: HuggingFaceDatasetDetailResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
    )
    def post(self, request, *args, **kwargs):
        try:
            dataset_id = request.validated_data.get("dataset_id", "")

            try:
                if not dataset_id:
                    return self._gm.bad_request(get_error_message("DATASET_ID_MISSING"))
                # Search for datasets
                from huggingface_hub.constants import ENDPOINT

                API_URL = f"{ENDPOINT}/api/datasets"

                # The organization's saved Hugging Face key, or no token.
                organization = (
                    getattr(request, "organization", None) or request.user.organization
                )
                headers = hub_headers(
                    organization_hub_token(organization.id) if organization else None
                )

                response = requests.get(
                    API_URL, params={"id": dataset_id}, headers=headers, timeout=30
                )
                if response.status_code != 200:
                    return self._gm.bad_request(
                        f"{get_error_message('FAILED_TO_FETCH_DATASET')}: {response.status_code} {response.text}"
                    )

                dataset = response.json()[0]
                formatted_datasets = {
                    "id": dataset["id"],
                    "name": dataset.get("name", dataset["id"]),
                    "description": dataset.get("description", ""),
                    "downloads": dataset.get("downloads", 0),
                    "likes": dataset.get("likes", 0),
                    "tags": dataset.get("tags", []),
                    "author": dataset.get("author"),
                }

                return self._gm.success_response(
                    {
                        "message": "Dataset details retrieved successfully",
                        "dataset": formatted_datasets,
                    }
                )

            except IndexError:
                return self._gm.bad_request(get_error_message("DATASET_NOT_FOUND"))

            except Exception:
                return self._gm.bad_request(
                    f"{get_error_message('FAILED_TO_FETCH_DATASET')}"
                )

        except Exception as e:
            logger.exception(
                f"huggingface: Error in loading the dataset from huggingface: {str(e)}"
            )
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_LOAD_DATASET_FROM_HUGGINGFACE")
            )


class ExtractJsonColumnView(APIView):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    def _process_cell(self, cell, json_key):
        """Process a single cell and extract JSON value"""
        try:
            close_old_connections()
            if cell.value:
                # Try standard JSON first (handles true/false/null correctly).
                # Fall back to ast.literal_eval for Python-dict-style strings
                # (single-quoted keys, True/False/None literals).
                try:
                    json_data = json.loads(cell.value)
                except (ValueError, TypeError):
                    python_obj = ast.literal_eval(cell.value)
                    json_data = json.loads(json.dumps(python_obj))

                # Parse back to Python object if needed
                # print(cell.value,"cell.value*****")
                # json_data = json.loads(cell.value.replace("None", "null").replace("'", '"'))
                # Handle nested keys using dot notation (e.g., "key1.key2")
                value = json_data
                for key in json_key.split("."):
                    value = value.get(key, None)
                return str(value) if value is not None else None
            return None
        except Exception as e:
            logger.error("Error in json extract _process_cell", str(e))
            return None
        finally:
            close_old_connections()

    def post(self, request, dataset_id, *args, **kwargs):
        try:
            column_id = request.data.get("column_id")
            json_key = request.data.get("json_key")
            new_column_name = request.data.get("new_column_name")
            concurrency = request.data.get(
                "concurrency", 5
            )  # Default to 5 concurrent workers

            if not all([column_id, json_key]):
                return self._gm.bad_request(
                    get_error_message("MISSING_COLUMN_ID_AND_JSON_KEY")
                )

            # Validate max_workers
            try:
                concurrency = int(concurrency)
                if concurrency < 1:
                    return self._gm.bad_request(
                        get_error_message("CONCURRENCY_NOT_POSITIVE")
                    )
                if concurrency > 10:
                    return self._gm.bad_request(
                        get_error_message("CONCURRENCY_EXCEEDS_MAX")
                    )
            except ValueError:
                return self._gm.bad_request(get_error_message("CONCURRENCY_INVALID"))

            org = getattr(request, "organization", None) or request.user.organization
            dataset = get_object_or_404(
                Dataset,
                id=dataset_id,
                organization=org,
                deleted=False,
            )

            if Column.objects.filter(
                name=new_column_name, dataset=dataset, deleted=False
            ).exists():
                return self._gm.bad_request(get_error_message("COLUMN_NAME_EXISTS"))
            # Get source column and verify it exists
            source_column = get_object_or_404(
                Column, id=column_id, dataset=dataset, deleted=False
            )

            # Create new column
            new_column = Column.objects.create(
                name=new_column_name or f"{source_column.name}_{json_key}",
                data_type=DataTypeChoices.TEXT.value,
                source=SourceChoices.EXTRACTED_JSON.value,
                dataset=dataset,
                metadata={
                    "source_column_id": str(source_column.id),
                    "json_key": json_key,
                    "concurrency": concurrency,
                },
            )

            # Update dataset's column order and config
            column_order = dataset.column_order or []
            column_order.append(str(new_column.id))

            column_config = dataset.column_config or {}
            column_config[str(new_column.id)] = {"is_visible": True, "is_frozen": None}

            dataset.column_order = column_order
            dataset.column_config = column_config
            dataset.save()
            Column.objects.filter(id=new_column.id).update(
                status=StatusType.RUNNING.value
            )
            extract_json_async.delay(
                column_id, json_key, concurrency, dataset_id, new_column.id
            )

            return self._gm.success_response(
                {
                    "message": "New column created successfully",
                    "new_column_id": str(new_column.id),
                    "new_column_name": new_column.name,
                }
            )

        except Exception as e:
            # If an error occurs, clean up the partially created column
            try:
                if "new_column" in locals():
                    new_column.delete()
            except Exception:
                pass
            logger.exception(f"Error in creation of json column: {str(e)}")
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_CREATE_JSON_COLUMN")
            )


@temporal_activity(time_limit=3600, queue="tasks_l")
def extract_json_async(column_id, json_key, concurrency, dataset_id, new_column_id):
    concurrency = bounded_concurrency(concurrency)
    view = ExtractJsonColumnView()
    # Process cells concurrently
    Column.objects.filter(id=new_column_id).update(status=StatusType.RUNNING.value)
    source_cells = Cell.objects.filter(column_id=column_id, deleted=False)
    new_cells = []
    total_processed = 0
    failed_cells = 0

    # Wrap function with OTel context propagation for thread safety
    wrapped_process_cell = wrap_for_thread(view._process_cell)

    with ThreadPoolExecutor(max_workers=concurrency) as executor:
        # Submit all cells for processing
        future_to_cell = {
            executor.submit(wrapped_process_cell, cell, json_key): cell
            for cell in source_cells
        }

        # Process results as they complete
        for future in as_completed(future_to_cell):
            cell = future_to_cell[future]
            try:
                value = future.result()
                new_cells.append(
                    Cell(
                        dataset_id=dataset_id,
                        column_id=new_column_id,
                        row=cell.row,
                        value=value,
                    )
                )
                total_processed += 1
            except Exception as e:
                failed_cells += 1
                logger.error(f"Error processing cell: {str(e)}")
                # Create a failed cell with error information
                new_cells.append(
                    Cell(
                        dataset_id=dataset_id,
                        column_id=new_column_id,
                        row=cell.row,
                        value=None,
                        value_infos=json.dumps({"reason": str(e)}),
                        status=CellStatus.ERROR.value,
                    )
                )

    # Bulk create all cells at once
    if new_cells:
        Cell.objects.bulk_create(new_cells)
    Column.objects.filter(id=new_column_id).update(status=StatusType.COMPLETED.value)
    # insert_embeddings_task.delay(column_ids=[str(new_column_id)])


class ClassifyColumnView(APIView):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    def _classify_cell(self, cell, labels, model):
        """Classify a single cell's content into one of the given labels"""
        try:
            close_old_connections()
            if not cell.value:
                return None, None

            prompt = (
                f"Classify the following text into exactly one of these labels: {', '.join(labels)}.\n\n"
                f"Text: {cell.value}\n\n"
                f"Strictly return only the label, nothing else."
            )

            run_prompt = RunPrompt(
                model=model,
                organization_id=cell.column.dataset.organization.id,
                messages=[{"role": "user", "content": prompt}],
                temperature=0.3,  # Lower temperature for more consistent results
                frequency_penalty=0.0,  # Default frequency penalty
                presence_penalty=0.0,  # Default presence penalty
                max_tokens=4000,  # Default max tokens
                top_p=1.0,  # Default top_p
                response_format={},  # Default response format
                tool_choice=None,  # Default tool choice
                tools=[],  # Default tools
                output_format="string",  # Default output format
                workspace_id=(
                    cell.column.dataset.workspace.id
                    if cell.column.dataset.workspace
                    else None
                ),
            )

            classification, value_infos = run_prompt.litellm_response()
            # Clean up response and verify it's in labels
            classification = classification.strip().lower()
            return (
                (
                    classification
                    if classification in [label.lower() for label in labels]
                    else None
                ),
                value_infos,
            )

        except Exception as e:
            logger.exception(f"Error classifying cell: {str(e)}")
            return str(e), {"reason": str(e)}
        finally:
            close_old_connections()

    def post(self, request, dataset_id, *args, **kwargs):
        try:
            column_id = request.data.get("column_id")
            labels = request.data.get("labels", [])
            model = request.data.get("language_model_id", "gpt-4o")
            concurrency = request.data.get("concurrency", 5)
            new_column_name = request.data.get("new_column_name")

            # Validation
            if not column_id or not labels:
                return self._gm.bad_request(
                    get_error_message("MISSING_COLUMN_ID_AND_LABELS")
                )

            if not isinstance(labels, list) or len(labels) < 2:
                return self._gm.bad_request(get_error_message("LABELS_LIST_NOT_VALID"))

            # Get source column
            source_column = get_object_or_404(
                Column, id=column_id, dataset_id=dataset_id, deleted=False
            )

            if Column.objects.filter(
                name=new_column_name, dataset=dataset_id, deleted=False
            ).exists():
                return self._gm.bad_request(get_error_message("COLUMN_NAME_EXISTS"))

            # Create new column
            new_column = Column.objects.create(
                name=new_column_name or f"{source_column.name}_classification",
                data_type=DataTypeChoices.TEXT.value,
                source=SourceChoices.CLASSIFICATION.value,
                dataset_id=dataset_id,
                metadata={
                    "classification_labels": labels,
                    "model_used": model,
                    "source_column_id": str(column_id),
                    "concurrency": concurrency,
                },
            )

            # Update dataset's column order and config
            dataset = source_column.dataset
            column_order = dataset.column_order or []
            column_order.append(str(new_column.id))

            column_config = dataset.column_config or {}
            column_config[str(new_column.id)] = {"is_visible": True, "is_frozen": None}

            dataset.column_order = column_order
            dataset.column_config = column_config
            dataset.save()
            Column.objects.filter(id=new_column.id).update(
                status=StatusType.RUNNING.value
            )
            classify_column_async.delay(
                column_id, labels, model, concurrency, dataset_id, new_column.id
            )

            return self._gm.success_response(
                {
                    "message": "Classification column created successfully",
                    "new_column_id": str(new_column.id),
                    "new_column_name": new_column.name,
                }
            )

        except Exception as e:
            # Cleanup on error
            try:
                if "new_column" in locals():
                    new_column.delete()
            except Exception:
                pass
            logger.exception(f"Error in creating the classification column: {str(e)}")
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_CREATE_CLASSIFY_COLUMN")
            )


@temporal_activity(time_limit=3600, queue="tasks_l")
def classify_column_async(
    column_id, labels, model, concurrency, dataset_id, new_column_id
):
    concurrency = bounded_concurrency(concurrency)
    view = ClassifyColumnView()
    # Process cells concurrently
    source_cells = Cell.objects.filter(column_id=column_id, deleted=False)
    new_cells = []
    total_processed = 0
    failed_cells = 0
    Column.objects.filter(id=new_column_id).update(status=StatusType.RUNNING.value)

    # Wrap function with OTel context propagation for thread safety
    wrapped_classify_cell = wrap_for_thread(view._classify_cell)

    with ThreadPoolExecutor(max_workers=concurrency) as executor:
        future_to_cell = {
            executor.submit(wrapped_classify_cell, cell, labels, model): cell
            for cell in source_cells
        }

        for future in as_completed(future_to_cell):
            cell = future_to_cell[future]
            try:
                classification, value_infos = future.result()
                if value_infos and "reason" in value_infos:
                    failed_cells += 1
                    new_cells.append(
                        Cell(
                            dataset_id=dataset_id,
                            column_id=new_column_id,
                            row=cell.row,
                            value=None,
                            value_infos=json.dumps(value_infos),
                            status=CellStatus.ERROR.value,
                        )
                    )
                else:
                    new_cells.append(
                        Cell(
                            dataset_id=dataset_id,
                            column_id=new_column_id,
                            row=cell.row,
                            value=classification,
                            value_infos=json.dumps(value_infos if value_infos else {}),
                        )
                    )
                    total_processed += 1
            except Exception:
                failed_cells += 1

    # Bulk create all cells
    if new_cells:
        Cell.objects.bulk_create(new_cells)
    Column.objects.filter(id=new_column_id).update(status=StatusType.COMPLETED.value)
    # insert_embeddings_task.delay(column_ids=[str(new_column_id)])


class ExtractEntitiesView(APIView):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    def _extract_entities(self, cell, instruction, model):
        """Extract entities from a single cell's content based on instruction"""
        try:
            close_old_connections()
            if not cell.value:
                return None, None

            prompt = f"""
            You are an AI assistant tasked with extracting entities from a given text based on a specific instruction. Your goal is to accurately identify and list the entities that match the given criteria. Follow these steps carefully:

1. First, you will be given an instruction for entity extraction. This instruction will guide what kind of entities you need to identify. Pay close attention to it:

<instruction>
{instruction}
</instruction>

2. Next, you will be presented with a text to analyze. Read through this text carefully, keeping the extraction instruction in mind:

<text>
{cell.value}
</text>

3. Extract the entities from the text according to the given instruction. Be thorough and accurate in your extraction.

4. Format your response as a JSON array of strings. Each entity you extract should be a separate string within this array.

5. Your output should strictly adhere to this format:
['entity1', 'entity2', 'entity3', ...]

6. Do not include any explanations, comments, or additional information. Your response should consist solely of the JSON array.

7. If no entities are found that match the instruction, return an empty array: []

8. Before finalizing your response, double-check the following:
   - Have you extracted all relevant entities according to the instruction?
   - Is your output formatted correctly as a JSON array of strings?
   - Have you removed any explanations or additional text?


9. Output your final response, ensuring it meets all the above requirements.

Remember, accuracy and adherence to the specified format are crucial. Your task is complete once you have provided the correctly formatted JSON array of extracted entities.

            """

            run_prompt = RunPrompt(
                model=model,
                organization_id=cell.column.dataset.organization.id,
                messages=[{"role": "user", "content": prompt}],
                temperature=0.3,
                frequency_penalty=0.0,
                presence_penalty=0.0,
                max_tokens=4000,
                top_p=1.0,
                response_format={},
                tool_choice=None,
                tools=[],
                output_format="array",
                workspace_id=(
                    cell.column.dataset.workspace.id
                    if cell.column.dataset.workspace
                    else None
                ),
            )

            entities, value_infos = run_prompt.litellm_response()

            # Ensure the response is a valid array
            if isinstance(entities, list):
                return json.dumps(entities), value_infos
            elif isinstance(entities, dict) and "entities" in entities:
                return json.dumps(entities["entities"]), value_infos
            else:
                return None, None

        except Exception as e:
            logger.exception(f"Error extracting entities: {str(e)}")
            return str(e), {"reason": str(e)}
        finally:
            close_old_connections()

    def post(self, request, dataset_id, *args, **kwargs):
        try:
            column_id = request.data.get("column_id")
            instruction = request.data.get("instruction")
            model = request.data.get("language_model_id", "gpt-4")
            concurrency = request.data.get("concurrency", 5)
            new_column_name = request.data.get("new_column_name")

            # Validation
            if not all([column_id, instruction]):
                return self._gm.bad_request(
                    get_error_message("MISSING_COLUMN_ID_AND_INSTRUCTIONS")
                )

            # Get source column
            source_column = get_object_or_404(
                Column, id=column_id, dataset_id=dataset_id, deleted=False
            )

            if Column.objects.filter(
                name=new_column_name, dataset=dataset_id, deleted=False
            ).exists():
                return self._gm.bad_request(get_error_message("COLUMN_NAME_EXISTS"))

            # Create new column
            new_column = Column.objects.create(
                name=new_column_name or f"{source_column.name}_entities",
                data_type=DataTypeChoices.ARRAY.value,
                source=SourceChoices.EXTRACTED_ENTITIES.value,
                dataset_id=dataset_id,
                metadata={
                    "instruction": instruction,
                    "model_used": model,
                    "source_column_id": str(column_id),
                    "concurrency": concurrency,
                },
            )

            # Update dataset's column order and config
            dataset = source_column.dataset
            column_order = dataset.column_order or []
            column_order.append(str(new_column.id))

            column_config = dataset.column_config or {}
            column_config[str(new_column.id)] = {"is_visible": True, "is_frozen": None}

            dataset.column_order = column_order
            dataset.column_config = column_config
            dataset.save()
            Column.objects.filter(id=new_column.id).update(
                status=StatusType.RUNNING.value
            )

            extract_async.delay(
                column_id, instruction, model, concurrency, dataset_id, new_column.id
            )

            return self._gm.success_response(
                {
                    "message": "Entity extraction completed successfully",
                }
            )

        except Exception as e:
            # Cleanup on error
            try:
                if "new_column" in locals():
                    new_column.delete()
            except Exception:
                pass
            logger.exception(f"Error in extracting the entities: {str(e)}")
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_EXTRACT_ENTITY")
            )


@temporal_activity(time_limit=3600, queue="tasks_l")
def extract_async(
    source_column_id, instruction, model, concurrency, dataset_id, new_column_id
):
    concurrency = bounded_concurrency(concurrency)
    # Process cells concurrently
    source_cells = Cell.objects.filter(column_id=source_column_id, deleted=False)
    new_cells = []
    Column.objects.filter(id=new_column_id).update(status=StatusType.RUNNING.value)
    total_processed = 0
    failed_cells = 0
    view = ExtractEntitiesView()

    # Wrap function with OTel context propagation for thread safety
    wrapped_extract_entities = wrap_for_thread(view._extract_entities)

    with ThreadPoolExecutor(max_workers=concurrency) as executor:
        future_to_cell = {
            executor.submit(wrapped_extract_entities, cell, instruction, model): cell
            for cell in source_cells
        }

        for future in as_completed(future_to_cell):
            cell = future_to_cell[future]
            try:
                entities, value_infos = future.result()
                if value_infos and "reason" in value_infos:
                    failed_cells += 1
                    new_cells.append(
                        Cell(
                            dataset_id=dataset_id,
                            column_id=new_column_id,
                            row=cell.row,
                            value=None,
                            value_infos=json.dumps(value_infos),
                            status=CellStatus.ERROR.value,
                        )
                    )
                else:
                    new_cells.append(
                        Cell(
                            dataset_id=dataset_id,
                            column_id=new_column_id,
                            row=cell.row,
                            value=entities,
                            value_infos=json.dumps(value_infos if value_infos else {}),
                        )
                    )
                    total_processed += 1
            except Exception as e:
                logger.error(f"Failed to process cell: {str(e)}")
                failed_cells += 1

    # Bulk create all cells
    if new_cells:
        Cell.objects.bulk_create(new_cells)

    Column.objects.filter(id=new_column_id).update(status=StatusType.COMPLETED.value)
    # insert_embeddings_task.delay(column_ids=[str(new_column_id)])


class AddApiColumnView(APIView):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    def _replace_variables(self, value, row):
        """Replace variables in a string with actual cell values"""
        if isinstance(value, str) and re.search(r"\{{.*?\}}", value):
            matches = re.findall(r"\{{(.*?)\}}", value)
            for match in matches:
                try:
                    cell = Cell.objects.get(column__id=match, row=row)
                    value = value.replace(
                        f"{{{{{match}}}}}",
                        str(cell.value) if cell.value is not None else "",
                    )
                except Exception as e:
                    logger.error(f"Error replacing variable: {str(e)}")
        return value

    def _make_api_call(self, cell, config, dataset=None, raise_errors=False):
        """Make API call for a single cell and return the result.

        Secrets resolve only within ``dataset`` (the cell's dataset when not
        given), and the request goes only to a checked public address. With
        ``raise_errors``, a refused address, an unresolved host or a missing
        secret raises ``ApiColumnError`` so the caller can mark the cell as an
        error; otherwise its message is returned as the value.
        """

        def secret_value(secret_id):
            scope = dataset if dataset is not None else dataset_for_cell(cell)
            return resolve_secret_value(secret_id, scope)

        try:
            # Process parameters
            processed_params = {}
            for param_name, param_config in config.get("params", {}).items():
                if param_config["type"] == "PlainText":
                    processed_params[param_name] = param_config["value"]
                elif param_config["type"] == "Secret":
                    processed_params[param_name] = secret_value(param_config["value"])
                elif param_config["type"] == "Variable":
                    try:
                        param_cell = Cell.objects.get(
                            column__id=self._replace_variables(
                                param_config["value"], cell.row
                            ),
                            row=cell.row,
                        )
                        processed_params[param_name] = param_cell.value
                    except Exception as e:
                        logger.error(f"Error replacing variable: {str(e)}")

            # Process headers
            processed_headers = {}
            for header_name, header_config in config.get("headers", {}).items():
                if header_config["type"] == "PlainText":
                    processed_headers[header_name] = header_config["value"]
                elif header_config["type"] == "Secret":
                    processed_headers[header_name] = secret_value(
                        header_config["value"]
                    )
                elif header_config["type"] == "Variable":
                    try:
                        header_cell = Cell.objects.get(
                            column__id=self._replace_variables(
                                header_config["value"], cell.row
                            ),
                            row=cell.row,
                        )
                        processed_headers[header_name] = header_cell.value
                    except Exception as e:
                        logger.error(f"Error replacing variable: {str(e)}")

            # Process body if it exists
            body = {}
            if "body" in config:
                for key, values in config["body"].items():
                    if not cell:
                        body[key] = values
                    else:
                        body[key] = self._replace_variables(values, cell.row)

            # Process URL
            url = config["url"]

            # Make the API call (checked address, redirects not followed)
            response = send_api_request(
                method=config["method"],
                url=url,
                params=processed_params,
                headers=processed_headers,
                body=body,
            )
            if 300 <= response.status_code < 400:
                return redirect_message(response.status_code), {
                    "response_status": response.status_code
                }
            if response.status_code >= 400:
                reason = (getattr(response, "reason", None) or "").strip()
                detail = f" ({reason})" if reason else ""
                message = (
                    f"API request failed with status {response.status_code}{detail}."
                )
                if raise_errors:
                    raise ApiColumnError(message)
                return message, {"response_status": response.status_code}
            text = response_text(response)

            # Process response based on output_type
            if config["output_type"] == "string":
                return str(text), {"response_status": response.status_code}
            elif config["output_type"] == "object":
                return json.loads(text), {"response_status": response.status_code}
            elif config["output_type"] == "array":
                return json.dumps(json.loads(text)), {
                    "response_status": response.status_code
                }
            elif config["output_type"] == "number":
                return str(text), {"response_status": response.status_code}
            else:
                return text, {"response_status": response.status_code}

        except ApiColumnError as e:
            if raise_errors:
                raise
            return str(e), {"response_status": 400}
        except Exception as e:
            logger.exception(f"API call error: {str(e)}")
            return str(e), {"response_status": 400}

    def post(self, request, dataset_id, *args, **kwargs):
        try:
            column_name = request.data.get("column_name")
            config = request.data.get("config")  # URL, method, params, headers, body
            concurrency = request.data.get("concurrency", 5)

            if not all([column_name, config]):
                return self._gm.bad_request(
                    get_error_message("MISSING_COLUMN_NAME_AND_CONFIG")
                )

            # Validate config
            required_fields = ["url", "method", "output_type"]
            if not all(field in config for field in required_fields):
                return self._gm.bad_request(
                    f"Config must include: {', '.join(required_fields)}"
                )

            if Column.objects.filter(
                name=column_name, dataset=dataset_id, deleted=False
            ).exists():
                return self._gm.bad_request(get_error_message("COLUMN_NAME_EXISTS"))

            # Create new column
            new_column = Column.objects.create(
                name=column_name,
                data_type=DataTypeChoices.TEXT.value,  # You might want to make this configurable
                source=SourceChoices.API_CALL.value,
                dataset_id=dataset_id,
                metadata={
                    "api_config": {
                        "url": config["url"],
                        "method": config["method"],
                        "output_type": config["output_type"],
                        "params": config.get("params", {}),
                        "headers": config.get("headers", {}),
                        "body": config.get("body", {}),
                    },
                    "concurrency": concurrency,
                },
            )

            # Update dataset's column order and config
            dataset = Dataset.objects.get(id=dataset_id)
            column_order = dataset.column_order or []
            column_order.append(str(new_column.id))

            column_config = dataset.column_config or {}
            column_config[str(new_column.id)] = {"is_visible": True, "is_frozen": None}

            dataset.column_order = column_order
            dataset.column_config = column_config
            dataset.save()
            Column.objects.filter(id=new_column.id).update(
                status=StatusType.RUNNING.value
            )
            add_api_column_async.delay(config, dataset_id, concurrency, new_column.id)

            return self._gm.success_response(
                {
                    "message": "API column created successfully",
                    "new_column_id": str(new_column.id),
                    "new_column_name": new_column.name,
                }
            )

        except Exception as e:
            # Clean up on error
            try:
                if "new_column" in locals():
                    new_column.delete()
            except Exception:
                pass
            logger.exception(f"Error in creating the api column: {str(e)}")
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_CREATE_API_COLUMN")
            )


@temporal_activity(time_limit=3600, queue="tasks_l")
def add_api_column_async(config, dataset_id, concurrency, new_column_id):
    concurrency = bounded_concurrency(concurrency)
    view = AddApiColumnView()
    # Loaded once so secrets are not looked up through each cell's dataset.
    datasets = Dataset.no_workspace_objects.select_related("workspace")
    dataset = datasets.filter(id=dataset_id).first()
    # Process all rows
    rows = Row.objects.filter(dataset_id=dataset_id, deleted=False)
    new_cells = []
    total_processed = 0
    failed_cells = 0
    Column.objects.filter(id=new_column_id).update(status=StatusType.RUNNING.value)

    # A refused address or a missing secret raises, so the cell is an error.
    make_api_call = partial(view._make_api_call, raise_errors=True)
    # Wrap function with OTel context propagation for thread safety
    wrapped_make_api_call = wrap_for_thread(make_api_call)

    with ThreadPoolExecutor(max_workers=concurrency) as executor:
        # Create a cell for each row and submit API calls
        future_to_cell = {}
        for row in rows:
            cell = Cell(
                dataset_id=dataset_id, column_id=new_column_id, row=row, value=None
            )
            future = executor.submit(wrapped_make_api_call, cell, config, dataset)
            future_to_cell[future] = cell

        # Process results as they complete
        for future in as_completed(future_to_cell):
            cell = future_to_cell[future]
            try:
                value, value_infos = future.result()
                cell.value = value
                cell.value_infos = json.dumps(value_infos) if value_infos else None
                new_cells.append(cell)
                total_processed += 1
            except ApiColumnError as e:
                failed_cells += 1
                cell.value = None
                cell.value_infos = json.dumps({"reason": str(e)})
                cell.status = CellStatus.ERROR.value
                new_cells.append(cell)
            except Exception as e:
                failed_cells += 1
                logger.error(f"Error processing cell: {str(e)}")

    # Bulk create all cells
    if new_cells:
        Cell.objects.bulk_create(new_cells)
    Column.objects.filter(id=new_column_id).update(status=StatusType.COMPLETED.value)
    # insert_embeddings_task.delay(column_ids=[str(new_column_id)])


class ExecutePythonCodeView(APIView):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    def _execute_python_code(self, row, code):
        """Execute restricted Python code for a single row

        WARNING: This executes user-provided code. Use with caution and only
        for trusted users. Consider implementing proper sandboxing.
        """
        try:
            if contains_sql(code):
                return "Raw SQL queries are not allowed in Python code.", {
                    "reason": "Raw SQL queries are not allowed in Python code."
                }

            # Additional security checks
            dangerous_imports = [
                "os",
                "sys",
                "subprocess",
                "eval",
                "exec",
                "__import__",
            ]
            for dangerous in dangerous_imports:
                if dangerous in code:
                    return f"Import of '{dangerous}' is not allowed.", {
                        "reason": f"Import of '{dangerous}' is not allowed for security reasons."
                    }

            # Fetch cells for the row with column names
            cells = Cell.objects.filter(row=row, deleted=False).select_related("column")

            # Create kwargs from cell data
            kwargs = {cell.column.name: cell.value for cell in cells}

            # Restricted globals - only safe builtins
            safe_builtins = {
                "abs": abs,
                "all": all,
                "any": any,
                "bool": bool,
                "dict": dict,
                "enumerate": enumerate,
                "filter": filter,
                "float": float,
                "int": int,
                "len": len,
                "list": list,
                "map": map,
                "max": max,
                "min": min,
                "range": range,
                "round": round,
                "set": set,
                "sorted": sorted,
                "str": str,
                "sum": sum,
                "tuple": tuple,
                "zip": zip,
            }
            _global_namespace = {"__builtins__": safe_builtins}
            local_namespace = {}

            # Execute the provided code with restricted globals
            # WARNING: This still has security implications and should be properly sandboxed
            # exec(code, _global_namespace, local_namespace)  # nosec B102 - sandboxed execution

            # Validate presence of `main()` function
            if "main" not in local_namespace or not callable(local_namespace["main"]):
                raise ValueError("Code must define a callable 'main' function.")

            result = local_namespace["main"](**kwargs)

            return str(result), None

        except Exception as e:
            traceback.format_exc()
            return str(e), {"reason": str(e)}

    def post(self, request, dataset_id, *args, **kwargs):
        try:
            code = request.data.get("code")
            new_column_name = request.data.get("new_column_name")
            concurrency = request.data.get("concurrency", 5)

            # Validation
            if not all([code]):
                return self._gm.bad_request(get_error_message("CODE_MISSING"))

            if Column.objects.filter(
                name=new_column_name, dataset=dataset_id, deleted=False
            ).exists():
                return self._gm.bad_request(get_error_message("COLUMN_NAME_EXISTS"))

            # Create new column
            new_column = Column.objects.create(
                name=new_column_name if new_column_name else "Python Code Output",
                data_type=DataTypeChoices.TEXT.value,
                source=SourceChoices.PYTHON_CODE.value,
                dataset_id=dataset_id,
                metadata={"python_code": code, "concurrency": concurrency},
            )

            # Update dataset's column order and config
            dataset = Dataset.objects.get(id=dataset_id)
            column_order = dataset.column_order or []
            column_order.append(str(new_column.id))

            column_config = dataset.column_config or {}
            column_config[str(new_column.id)] = {"is_visible": True, "is_frozen": None}

            dataset.column_order = column_order
            dataset.column_config = column_config
            dataset.save()
            Column.objects.filter(id=new_column.id).update(
                status=StatusType.RUNNING.value
            )
            execute_python_code_async.delay(
                code, dataset_id, concurrency, new_column.id
            )

            return self._gm.success_response(
                {
                    "message": "Python code execution completed successfully",
                    "new_column_id": str(new_column.id),
                    "new_column_name": new_column.name,
                }
            )

        except Exception as e:
            # Cleanup on error
            try:
                if "new_column" in locals():
                    new_column.delete()
            except Exception:
                pass
            logger.exception(f"Error in execution of code: {str(e)}")
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_EXECUTE_CODE")
            )


@temporal_activity(time_limit=3600, queue="tasks_s")
def execute_python_code_async(code, dataset_id, concurrency, new_column_id):
    concurrency = bounded_concurrency(concurrency)
    view = ExecutePythonCodeView()
    # Process rows concurrently
    rows = Row.objects.filter(dataset_id=dataset_id, deleted=False)
    new_cells = []
    total_processed = 0
    failed_cells = 0
    Column.objects.filter(id=new_column_id).update(status=StatusType.RUNNING.value)

    # Wrap function with OTel context propagation for thread safety
    wrapped_execute_python_code = wrap_for_thread(view._execute_python_code)

    with ThreadPoolExecutor(max_workers=concurrency) as executor:
        future_to_row = {
            executor.submit(wrapped_execute_python_code, row, code): row for row in rows
        }

        for future in as_completed(future_to_row):
            row = future_to_row[future]
            try:
                value, value_infos = future.result()
                if value_infos and "reason" in value_infos:
                    # Handle case where function returned error
                    new_cells.append(
                        Cell(
                            dataset_id=dataset_id,
                            column_id=new_column_id,
                            row=row,
                            value=None,
                            value_infos=json.dumps(value_infos),
                            status=CellStatus.ERROR.value,
                        )
                    )
                    failed_cells += 1
                else:
                    new_cells.append(
                        Cell(
                            dataset_id=dataset_id,
                            column_id=new_column_id,
                            row=row,
                            value=value,
                            value_infos=json.dumps(value_infos if value_infos else {}),
                        )
                    )
                    total_processed += 1
            except Exception as e:
                logger.exception(f"Failed to process row: {str(e)}")
                failed_cells += 1
                # Create a failed cell with error information
                new_cells.append(
                    Cell(
                        dataset_id=dataset_id,
                        column_id=new_column_id,
                        row=row,
                        value=None,
                        value_infos=json.dumps({"reason": str(e)}),
                        status=CellStatus.ERROR.value,
                    )
                )

    # Bulk create all cells
    if new_cells:
        Cell.objects.bulk_create(new_cells)
    Column.objects.filter(id=new_column_id).update(status=StatusType.COMPLETED.value)
    # insert_embeddings_task.delay(column_ids=[str(new_column_id)])


class ConditionalColumnView(APIView):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    def _evaluate_condition(self, condition, row, org_id=None):
        """Evaluate a condition for a given row"""
        try:
            # Replace variables in condition with actual values
            if isinstance(condition, str) and re.search(r"\{{.*?\}}", condition):
                matches = re.findall(r"\{{(.*?)\}}", condition)
                for match in matches:
                    try:
                        cell = Cell.objects.get(column__id=match, row=row)
                        value = cell.value
                        if value:
                            try:
                                json_data = json.loads(value)
                                value = json.dumps(
                                    json_data
                                )  # Keep JSON data as string for evaluation
                            except json.JSONDecodeError:
                                value = str(value).strip().lower()
                        condition = condition.replace(
                            f"{{{{{match}}}}}",
                            str(cell.value) if cell.value is not None else "",
                        )
                    except Exception as e:
                        logger.error(f"Error replacing variable in condition: {str(e)}")
                        return False

            prompt = f"""
            You are an AI expert that has to evaluate if the given condition according to provided information is True or False . You will be given condition just strictly return True or False according to the condition.
            condition: {condition}
            """
            try:
                run_prompt = RunPrompt(
                    model="gpt-4o-mini",
                    organization_id=row.dataset.organization.id,
                    messages=[{"role": "user", "content": prompt}],
                    temperature=0.3,  # Lower temperature for more consistent results
                    frequency_penalty=0.0,  # Default frequency penalty
                    presence_penalty=0.0,  # Default presence penalty
                    max_tokens=4000,  # Default max tokens
                    top_p=1.0,  # Default top_p
                    response_format={},  # Default response format
                    tool_choice=None,  # Default tool choice
                    tools=[],  # Default tools
                    output_format="string",  # Default output format
                    workspace_id=(
                        row.dataset.workspace.id if row.dataset.workspace else None
                    ),
                )

            except Exception:
                run_prompt = RunPrompt(
                    model="gpt-4o-mini",
                    organization_id=org_id,
                    messages=[{"role": "user", "content": prompt}],
                    temperature=0.3,  # Lower temperature for more consistent results
                    frequency_penalty=0.0,  # Default frequency penalty
                    presence_penalty=0.0,  # Default presence penalty
                    max_tokens=4000,  # Default max tokens
                    top_p=1.0,  # Default top_p
                    response_format={},  # Default response format
                    tool_choice=None,  # Default tool choice
                    tools=[],  # Default tools
                    output_format="string",  # Default output format
                    # workspace_id not available in fallback case
                )

            condition_status, value_infos = run_prompt.litellm_response()

            condition_status = True if condition_status == "True" else False
            return condition_status

        except Exception as e:
            logger.error(f"Error evaluating condition: {str(e)}")
            logger.error("traceback : ", traceback.format_exc())
            return False

    def _process_branch(self, row, branch_config, org_id=None):
        """Process a single branch configuration"""
        try:
            node_config = branch_config.get("branch_node_config", {})
            output_type = node_config.get("type")
            config = node_config.get("config", {})

            logger.exception(f"CONFIG:  {config}")

            # Get source column if specified
            source_column = None
            if config.get("column_id"):
                source_column = Column.objects.get(id=config["column_id"])

            if output_type == "static_value":
                return config.get("value"), None

            elif output_type == "column_value":
                if not config.get("column_id"):
                    return None, None
                cell = Cell.objects.get(column_id=config["column_id"], row=row)
                return cell.value, None

            elif output_type == "classification":
                if not source_column:
                    return None, None
                classifier = ClassifyColumnView()
                return classifier._classify_cell(
                    cell=Cell.objects.get(column=source_column, row=row),
                    labels=config.get("labels", []),
                    model=config.get("language_model_id"),
                )

            elif output_type == "extract_entities":
                if not source_column:
                    return None, None
                extractor = ExtractEntitiesView()
                return extractor._extract_entities(
                    cell=Cell.objects.get(column=source_column, row=row),
                    instruction=config.get("instruction"),
                    model=config.get("language_model_id"),
                )

            elif output_type == "extract_json":
                if not source_column:
                    return None, None
                json_extractor = ExtractJsonColumnView()
                result = json_extractor._process_cell(
                    cell=Cell.objects.get(column=source_column, row=row),
                    json_key=config.get("json_key"),
                )
                return result, None

            elif output_type == "extract_code":
                executor = ExecutePythonCodeView()
                return executor._execute_python_code(row, config.get("code"))

            elif output_type == "api_call":
                executor = AddApiColumnView()
                if not source_column:
                    return executor._make_api_call(
                        cell=None, config=config, dataset=row.dataset
                    )
                return executor._make_api_call(
                    cell=Cell.objects.get(column=source_column, row=row),
                    config=config,
                    dataset=row.dataset,
                )

            elif output_type == "run_prompt":
                executor = RunPrompt(
                    model=config.get("model"),
                    organization_id=org_id,
                    messages=config.get("messages"),
                    temperature=config.get(
                        "temperature"
                    ),  # Lower temperature for more consistent results
                    frequency_penalty=config.get(
                        "frequency_penalty"
                    ),  # Default frequency penalty
                    presence_penalty=config.get(
                        "presence_penalty"
                    ),  # Default presence penalty
                    max_tokens=config.get("max_tokens"),  # Default max tokens
                    top_p=config.get("top_p"),  # Default top_p
                    response_format=config.get(
                        "response_format"
                    ),  # Default response format
                    tool_choice=config.get("tool_choice"),  # Default tool choice
                    tools=config.get("tools"),  # Default tools
                    output_format=config.get("output_format"),  # Default output format
                    workspace_id=(
                        row.dataset.workspace.id if row.dataset.workspace else None
                    ),
                )
                return executor.litellm_response()

            elif output_type == "retrieval":
                executor = AddVectorDBColumnView()
                return executor._process_row(row, config, org_id)

            else:
                return None, None

        except Exception as e:
            logger.exception(f"Error processing branch: {str(e)}")
            return None, None

    def _process_row(self, row, config, org_id=None):
        """Process a single row through all conditions"""
        try:
            final_value = None
            final_value_infos = None

            # Track if any condition has been met
            condition_met = False

            logger.exception(f"CONFIG_FIRST: {config}")

            for branch in config:
                if not isinstance(branch, dict):
                    logger.error(f"Invalid branch format: {branch}")
                    continue

                branch_type = branch.get("branch_type", "").lower()
                condition = branch.get("condition", "")

                should_execute = False

                if branch_type == "if":
                    condition_met = self._evaluate_condition(condition, row, org_id)
                    should_execute = condition_met

                elif branch_type == "elif":
                    if (
                        not condition_met
                    ):  # Only check elif if no previous condition was true
                        condition_met = self._evaluate_condition(condition, row, org_id)
                        should_execute = condition_met

                elif branch_type == "else":
                    should_execute = not condition_met

                if should_execute:
                    value, value_infos = self._process_branch(
                        row, branch, org_id=org_id
                    )
                    if value is not None:
                        final_value = value
                        final_value_infos = value_infos
                        break  # Exit after first matching condition

            return final_value, final_value_infos

        except Exception as e:
            logger.error("traceback : ", traceback.format_exc())
            logger.error(f"Error processing row: {str(e)}")
            return str(e), {"reason": str(e)}

    def post(self, request, dataset_id, *args, **kwargs):
        try:
            config = request.data.get("config", [])
            new_column_name = request.data.get("new_column_name")
            concurrency = request.data.get("concurrency", 5)
            self.organization_id = (
                getattr(request, "organization", None) or request.user.organization.id
            )

            if not config:
                return self._gm.bad_request(get_error_message("CONFIG_MISSING"))
            if not new_column_name:
                return self._gm.bad_request(
                    get_error_message("NEW_COLUMN_NAME_MISSING")
                )

            dataset = Dataset.objects.get(id=dataset_id)

            # Same branch checks as the dynamic_columns view.
            config_error = conditional_api_config_error(config, dataset)
            if config_error:
                return self._gm.bad_request(config_error)

            if Column.objects.filter(
                name=new_column_name, dataset=dataset_id, deleted=False
            ).exists():
                return self._gm.bad_request(get_error_message("COLUMN_NAME_EXISTS"))

            # Create new column
            new_column = Column.objects.create(
                name=new_column_name,
                data_type=DataTypeChoices.TEXT.value,
                source=SourceChoices.CONDITIONAL.value,
                dataset_id=dataset_id,
                metadata={"conditional_config": config, "concurrency": concurrency},
            )

            # Update dataset configuration
            column_order = dataset.column_order or []
            column_order.append(str(new_column.id))

            column_config = dataset.column_config or {}
            column_config[str(new_column.id)] = {"is_visible": True, "is_frozen": None}

            dataset.column_order = column_order
            dataset.column_config = column_config
            dataset.save()
            Column.objects.filter(id=new_column.id).update(
                status=StatusType.RUNNING.value
            )

            conditional_column_async.delay(
                config, dataset_id, concurrency, new_column.id
            )

            return self._gm.success_response(
                {
                    "message": "Conditional column created successfully",
                    "new_column_id": str(new_column.id),
                    "new_column_name": new_column.name,
                }
            )

        except Exception as e:
            try:
                if "new_column" in locals():
                    new_column.delete()
            except Exception:
                pass
            logger.exception(f"Error in creating the conditional column: {str(e)}")
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_CRETE_CONDITIONAL_COLUMN")
            )


@temporal_activity(time_limit=3600, queue="tasks_l")
def conditional_column_async(config, dataset_id, concurrency, new_column_id):
    concurrency = bounded_concurrency(concurrency)
    view = ConditionalColumnView()
    # Process rows
    rows = Row.objects.filter(dataset_id=dataset_id, deleted=False)
    organization_id = Dataset.objects.get(id=dataset_id).organization.id
    new_cells = []
    total_processed = 0
    failed_cells = 0
    Column.objects.filter(id=new_column_id).update(status=StatusType.RUNNING.value)

    # Wrap function with OTel context propagation for thread safety
    wrapped_process_row = wrap_for_thread(view._process_row)

    with ThreadPoolExecutor(max_workers=concurrency) as executor:
        future_to_row = {
            executor.submit(wrapped_process_row, row, config, organization_id): row
            for row in rows
        }

        for future in as_completed(future_to_row):
            row = future_to_row[future]
            try:
                value, value_infos = future.result()
                if value_infos and "reason" in value_infos:
                    new_cells.append(
                        Cell(
                            dataset_id=dataset_id,
                            column_id=new_column_id,
                            row=row,
                            value=None,
                            value_infos=json.dumps(value_infos),
                            status=CellStatus.ERROR.value,
                        )
                    )
                else:
                    new_cells.append(
                        Cell(
                            dataset_id=dataset_id,
                            column_id=new_column_id,
                            row=row,
                            value=value,
                            value_infos=json.dumps(value_infos if value_infos else {}),
                        )
                    )
                    total_processed += 1
            except Exception as e:
                logger.error("traceback : ", traceback.format_exc())
                logger.error(f"Error processing row: {str(e)}")
                failed_cells += 1
                # Create a failed cell with error information
                new_cells.append(
                    Cell(
                        dataset_id=dataset_id,
                        column_id=new_column_id,
                        row=row,
                        value=None,
                        value_infos=json.dumps({"reason": str(e)}),
                        status=CellStatus.ERROR.value,
                    )
                )

    if new_cells:
        Cell.objects.bulk_create(new_cells)
    Column.objects.filter(id=new_column_id).update(status=StatusType.COMPLETED.value)
    # insert_embeddings_task.delay(column_ids=[str(new_column_id)])


class AddVectorDBColumnView(APIView):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]
    organization_id = None

    def _get_api_key_for_provider(self, organization_id, workspace_id, provider):
        """Get API key for a provider, filtering by workspace"""
        api_key_entry = ApiKey.objects.filter(
            organization_id=organization_id,
            workspace_id=workspace_id,
            provider=provider,
        ).first()
        if not api_key_entry:
            raise ValueError(
                f"API key not configured for {provider}. Please add your API key in settings."
            )
        return api_key_entry.actual_key

    @staticmethod
    def _secret_key(secret_id, dataset):
        """The stored key, looked up only among the secrets ``dataset`` may use;
        a secret owned elsewhere reads as missing."""
        return scoped_secrets(dataset).get(id=secret_id).actual_key

    def _query_vector_db(
        self, text_input, config, organization_id, workspace_id=None, dataset=None
    ):
        """Query vector database using text input. Qdrant and Weaviate
        columns are refused here, before any embedding or client call."""
        # Read before the try: the error log below names it even when the
        # embedding step fails first.
        sub_type = config.get("sub_type") if isinstance(config, dict) else None
        if sub_type in VECTOR_DB_URL_SUB_TYPES:
            raise ValueError(VECTOR_DB_UNAVAILABLE_MESSAGE)
        from model_hub.views.dynamic_columns import _invalid_embedding_config

        raw_embedding_config = (
            config.get("embedding_config") if isinstance(config, dict) else None
        )
        if _invalid_embedding_config(raw_embedding_config):
            raise ValueError("Invalid embedding_config")
        try:
            # 1. Set up the embedding model based on config
            embedding_config = raw_embedding_config or {}
            embedding_type = embedding_config.get("type", "")
            if embedding_type == "openai":
                embedding_vector = model_manager.get_embeddings(
                    text_input,
                    "openai",
                    embedding_config.get("model", "text-embedding-3-small"),
                    model_params={
                        "api_key": self._get_api_key_for_provider(
                            organization_id, workspace_id, "openai"
                        )
                    },
                )
            elif embedding_type == "huggingface":
                embedding_vector = model_manager.get_embeddings(
                    text_input,
                    "huggingface",
                    embedding_config.get("model", "all-mpnet-base-v2"),
                    model_params={
                        "api_key": self._get_api_key_for_provider(
                            organization_id, workspace_id, "huggingface"
                        )
                    },
                )
            elif embedding_type == "sentence_transformers":
                embedding_vector = model_manager.get_embeddings(
                    text_input,
                    "sentence_transformers",
                    embedding_config.get("model", "all-mpnet-base-v2"),
                    model_params={
                        "api_key": self._get_api_key_for_provider(
                            organization_id, workspace_id, "huggingface"
                        )
                    },
                )
            else:
                raise ValueError(f"Unsupported embedding type: {embedding_type}")

            if isinstance(embedding_vector, str):
                embedding_vector = [embedding_vector]

            # Ensure the vector has 512 dimensions
            if isinstance(embedding_vector, list) or hasattr(
                embedding_vector, "tolist"
            ):
                embedding_vector = np.array(
                    embedding_vector
                )  # Convert to numpy array for processing
                embedding_vector = embedding_vector[
                    : config.get("vector_length", 512)
                ]  # Truncate to 512 dimensions
                embedding_vector = (
                    embedding_vector.tolist()
                )  # Convert back to list for Weaviate

                # Debug logging
                logger.info(
                    f"Generated embedding vector with {len(embedding_vector)} dimensions"
                )
                logger.info(f"First 5 values: {embedding_vector[:5]}")

            # 3. Initialize vector store based on type
            if sub_type == "pinecone":
                return self._query_pinecone(embedding_vector, config, dataset)

            elif sub_type == "qdrant":
                return self._query_qdrant(embedding_vector, config, dataset)

            elif sub_type == "weaviate":
                return self._query_weaviate(
                    embedding_vector,
                    text_input,
                    config,
                    organization_id,
                    workspace_id,
                    dataset=dataset,
                )

            else:
                raise ValueError(f"Unsupported vector database type: {sub_type}")

        except ApiColumnError:
            # A refused or unresolved address fails the cell with its message.
            raise
        except Exception as e:
            logger.exception("vector_embedding_database_error", sub_type=sub_type)
            return str(e)

    def _query_pinecone(self, query, config, dataset=None):
        """
                {
            "indexName": "apicall2",
            "namespace": "garvit",
            "topK": 2,
            "queryKey": "vector",
            "embeddingConfig": {
                "model": "text-embedding-3-small",
                "type": "openai"
            },
            "key": "text",
            "concurrency": 2,
            "vectorLength": 512
        }

        """
        from tfc.utils.lazy_extras import load_extra

        Pinecone = load_extra("pinecone", "vectordb").Pinecone

        pc = Pinecone(api_key=self._secret_key(config["api_key"], dataset))
        index = pc.Index(config["index_name"])
        query_object = {}

        # Validate that query is not None or empty
        if not query or (isinstance(query, list) and len(query) == 0):
            raise ValueError("Query vector is empty or None")

        # Ensure query is a list of numbers
        if not isinstance(query, list):
            raise ValueError(f"Query must be a list, got {type(query)}")

        # Validate that all elements are numbers
        if not all(isinstance(x, int | float) for x in query):
            raise ValueError("All elements in query vector must be numbers")

        query_object["vector"] = query
        query_object["top_k"] = config["top_k"]
        query_object["namespace"] = config.get("namespace", "default")
        # Add include_metadata=True to get metadata
        query_object["include_metadata"] = True
        # Add include_values=True if you want vector values
        query_object["include_values"] = True

        results = index.query(**query_object)
        if not results["matches"]:
            return "No matches found"

        metadata_list = []
        for result in results["matches"]:
            metadata = result.get("metadata", {})
            if config.get("key"):
                metadata = metadata.get(config["key"])
            metadata_list.append(metadata)

        return metadata_list

        # Return both ID and full match info including metadata
        return metadata

    def _query_qdrant(self, query, config, dataset=None):
        """Query Qdrant vector database

                {
            "subType": "qdrant",
            "newColumnName": "valuss",
            "columnId": "dddb8ffb-1de1-4b98-a489-de6dd33eb884",
            "apiKey": "your-qdrant-api-key",
            "topK": 2,
            "embeddingConfig": {
                "model": "text-embedding-3-small",
                "type": "openai"
            },
            "concurrency": 2,
            "url": "https://0763e883-fc79-4636-a8e3-cdeb47f024be.us-east-1-0.aws.cloud.qdrant.io:6333",
            "collectionName": "mid",
            "key": "name",
            "vectorLength": 512
        }

                Args:
                    query: Vector to search for
                    config: Dictionary containing:
                        - api_key: Qdrant API key
                        - url: Qdrant instance URL (including port)
                        - collection_name: Name of collection to search
                        - top_k: Number of results to return (default: 1)
                        - query_key: Key for vector query (default: 'vector')

                Returns:
                    Dictionary containing search results and metadata
        """
        try:
            # Validate required config parameters
            required_params = ["api_key", "url", "collection_name"]
            missing_params = [p for p in required_params if not config.get(p)]
            if missing_params:
                raise ValueError(
                    f"Missing required parameters: {', '.join(missing_params)}"
                )

            # Initialize Qdrant client
            from tfc.utils.lazy_extras import load_extra

            QdrantClient = load_extra("qdrant_client", "vectordb").QdrantClient

            # The client resolves the host again when it connects, so this
            # narrows but does not fully close a DNS change in between.
            qdrant_url = check_client_address(config["url"])
            client = QdrantClient(
                url=qdrant_url,
                api_key=self._secret_key(config["api_key"], dataset),
            )
            # query=[0.2, 0.1, 0.9, 0.7]

            # Build search query
            query_object = {
                "collection_name": config["collection_name"],
                "query_vector": query,  # Qdrant expects 'query_vector' instead of 'vector'
                "limit": config.get("top_k", 5),  # Default to 1 if not specified
                "with_payload": True,  # Always get metadata
                "with_vectors": False,  # Don't return vectors by default for efficiency
            }

            # Execute search
            results = client.search(**query_object)

            if not results:
                return "No matches found"

            metadata_list = []
            for result in results:
                metadata = result.payload
                if config.get("key"):
                    metadata = metadata.get(config.get("key"))
                metadata_list.append(metadata)
            return metadata_list

        except ApiColumnError:
            raise
        except Exception as e:
            logger.error(f"Error querying Qdrant: {str(e)}")
            raise ValueError(f"Failed to query Qdrant: {str(e)}")  # noqa: B904

    def get_client(
        self,
        config,
        organization_id,
        workspace_id=None,
        use_hybrid=False,
        dataset=None,
    ):
        from tfc.utils.lazy_extras import load_extra

        weaviate = load_extra("weaviate", "vectordb")
        AuthApiKey = weaviate.AuthApiKey

        from model_hub.views.dynamic_columns import _invalid_embedding_config

        raw_embedding_config = (
            config.get("embedding_config") if isinstance(config, dict) else None
        )
        if _invalid_embedding_config(raw_embedding_config):
            raise ValueError("Invalid embedding_config")
        embedding_config = raw_embedding_config or {}
        embedding_type = embedding_config.get("type", "")
        key = None
        if embedding_type:
            key = self._get_api_key_for_provider(
                organization_id, workspace_id, embedding_type
            )

        auth = AuthApiKey(api_key=self._secret_key(config["api_key"], dataset))
        connect_kwargs = {"auth_client_secret": auth}
        if key and use_hybrid:
            connect_kwargs["additional_headers"] = {"X-OpenAI-Api-Key": key}

        # The client resolves both its hosts again when it connects, so this
        # narrows but does not fully close a DNS change in between.
        cluster_url = check_weaviate_address(config["url"])
        return weaviate.connect_to_wcs(
            cluster_url=cluster_url,
            auth_credentials=auth,
            # additional_headers=additional_headers or None
        )

    def _query_weaviate(
        self,
        query,
        text_input,
        config,
        organization_id,
        workspace_id=None,
        dataset=None,
    ):
        try:
            client = self.get_client(
                config,
                organization_id,
                workspace_id,
                config.get("search_type") == "hybrid",
                dataset=dataset,
            )

            search_type = config.get("search_type", "semantic_search")
            limit = config.get("top_k", 5)
            class_name = config["collection_name"]
            return_field = config.get("key")

            if search_type == "hybrid" and text_input:
                resp = (
                    client.query.get(class_name, [return_field])
                    .with_hybrid(query=text_input, alpha=0.5)
                    .with_limit(limit)
                    .do()
                )
            else:
                if not query:
                    raise ValueError("Vector query is required for semantic search")
                resp = (
                    client.query.get(class_name, [return_field])
                    .with_near_vector(
                        {"vector": query, "certainty": config.get("certainty", 0.0)}
                    )
                    .with_limit(limit)
                    .do()
                )

            data = resp.get("data", {})
            hits = data.get("Get", {}).get(class_name, [])
            if not hits:
                err = resp.get("errors", [{}])[0].get("message", "No results")
                return err

            results = [
                (
                    m.get(return_field)
                    if return_field
                    else {k: v for k, v in m.items() if k not in ("id", "_additional")}
                )
                for m in hits
            ]
            return results

        except ApiColumnError:
            raise
        except Exception as e:
            logger.error("Error in _query_weaviate", exc_info=True)
            raise ValueError(f"Failed to query Weaviate: {e}")  # noqa: B904

    def _process_row(self, row, column, config, organization_id, workspace_id=None):
        try:
            input_cell = Cell.objects.get(row=row, column=column)
            query = input_cell.value
            result_info = self._query_vector_db(
                query, config, organization_id, workspace_id, dataset=row.dataset
            )
            return result_info, {}
        except Exception as e:
            # One structured call: a positional arg with no %s in the event
            # could make the logger itself raise and replace this row's reason.
            logger.exception("vector_db_row_failed", error=str(e))
            return str(e), {"reason": str(e)}

    def post(self, request, dataset_id, *args, **kwargs):
        try:
            config = request.data
            self.organization_id = (
                getattr(request, "organization", None) or request.user.organization.id
            )
            column_id = config.get("column_id")
            new_column_name = config.get("new_column_name", "Vector DB Result")
            concurrency = config.get("concurrency", 5)

            if not all([column_id, config.get("sub_type"), config.get("api_key")]):
                return self._gm.bad_request(
                    get_error_message("MISSING_COLUMN_ID_SUB_TYPE_AND_API_KEY")
                )

            address_error = vector_db_config_error(config)
            if address_error:
                return self._gm.bad_request(address_error)

            input_column = get_object_or_404(
                Column, id=column_id, dataset_id=dataset_id
            )

            if Column.objects.filter(
                name=new_column_name, dataset=dataset_id, deleted=False
            ).exists():
                return self._gm.bad_request(get_error_message("COLUMN_NAME_EXISTS"))

            new_column = Column.objects.create(
                name=new_column_name,
                data_type=DataTypeChoices.ARRAY.value,
                source=SourceChoices.VECTOR_DB.value,
                dataset_id=dataset_id,
                metadata={
                    "vector_db_config": {
                        "sub_type": config["sub_type"],
                        "collection_name": config.get("collection_name"),
                        "url": config.get("url"),
                        "search_type": config.get("search_type"),
                        "key": config.get("key"),
                        "limit": config.get("limit", 1),
                        "index_name": config.get("index_name"),
                        "top_k": config.get("top_k", 1),
                        "namespace": config.get("namespace"),
                        "api_key": config.get("api_key"),
                        "embedding_config": config.get("embedding_config"),
                    },
                    "source_column_id": str(column_id),
                    "concurrency": concurrency,
                },
            )

            dataset = Dataset.objects.get(id=dataset_id)
            column_order = dataset.column_order or []
            column_order.append(str(new_column.id))

            column_config = dataset.column_config or {}
            column_config[str(new_column.id)] = {"is_visible": True, "is_frozen": None}

            dataset.column_order = column_order
            dataset.column_config = column_config
            dataset.save()

            # Ensure config is JSON serializable
            serializable_config = json.loads(json.dumps(config))
            Column.objects.filter(id=new_column.id).update(
                status=StatusType.RUNNING.value
            )

            add_vector_db_column_async.delay(
                serializable_config,
                dataset_id,
                concurrency,
                str(input_column.id),
                getattr(request, "organization", None) or request.user.organization.id,
                new_column.id,
                str(request.workspace.id) if request.workspace else None,
            )

            return self._gm.success_response(
                {
                    "message": "Vector DB column created successfully",
                    "new_column_id": str(new_column.id),
                    "new_column_name": new_column.name,
                }
            )

        except Exception as e:
            try:
                if "new_column" in locals():
                    new_column.delete()
            except Exception:
                pass
            logger.exception(f"Error in creating vector db column: {str(e)}")
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_CREATE_VECTOR_DB_COLUMN")
            )


@temporal_activity(time_limit=3600, queue="tasks_l")
def add_vector_db_column_async(
    config,
    dataset_id,
    concurrency,
    input_column_id,
    org_id,
    new_column_id,
    workspace_id=None,
):
    concurrency = bounded_concurrency(concurrency)
    # Ensure config is properly deserialized if needed
    if isinstance(config, str):
        config = json.loads(config)
    view = AddVectorDBColumnView()
    input_column = Column.objects.get(id=input_column_id)
    rows = Row.objects.filter(dataset_id=dataset_id, deleted=False)
    new_cells = []
    total_processed = 0
    failed_cells = 0
    Column.objects.filter(id=new_column_id).update(status=StatusType.RUNNING.value)

    # Wrap function with OTel context propagation for thread safety
    wrapped_process_row = wrap_for_thread(view._process_row)

    with ThreadPoolExecutor(max_workers=concurrency) as executor:
        future_to_row = {
            executor.submit(
                wrapped_process_row, row, input_column, config, org_id, workspace_id
            ): row
            for row in rows
        }

        for future in as_completed(future_to_row):
            row = future_to_row[future]
            try:
                value, value_infos = future.result()
                if value_infos and "reason" in value_infos:
                    # Handle case where function returned error
                    new_cells.append(
                        Cell(
                            dataset_id=dataset_id,
                            column_id=new_column_id,
                            row=row,
                            value=None,
                            value_infos=json.dumps(value_infos),
                            status=CellStatus.ERROR.value,
                        )
                    )
                    failed_cells += 1
                else:
                    new_cells.append(
                        Cell(
                            dataset_id=dataset_id,
                            column_id=new_column_id,
                            row=row,
                            value=value,
                            value_infos=json.dumps(value_infos if value_infos else {}),
                        )
                    )
                    total_processed += 1
            except Exception as e:
                logger.exception(f"Failed to process row: {str(e)}")
                failed_cells += 1
                # Create a failed cell with error information
                new_cells.append(
                    Cell(
                        dataset_id=dataset_id,
                        column_id=new_column_id,
                        row=row,
                        value=None,
                        value_infos=json.dumps({"reason": str(e)}),
                        status=CellStatus.ERROR.value,
                    )
                )

    if new_cells:
        Cell.objects.bulk_create(new_cells)
    Column.objects.filter(id=new_column_id).update(status=StatusType.COMPLETED.value)
    # insert_embeddings_task.delay(column_ids=[str(new_column_id)])


class GetEmbeddingsListView(APIView):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    @swagger_auto_schema(
        responses={200: EmbeddingsResponseSerializer, **MODEL_HUB_ERROR_RESPONSES}
    )
    def get(self, request, *args, **kwargs):
        try:
            # Model serving loads only these Hugging Face models, so the
            # catalog must not offer any other.
            approved_huggingface_models = (
                "Model ID to use for embeddings. Approved models: "
                + ", ".join(sorted(APPROVED_HUGGINGFACE_EMBEDDING_MODELS))
                + "."
            )
            # Define available embeddings and their configurations
            embeddings_list = {
                "openai": {
                    "name": "OpenAI Embeddings",
                    "description": "OpenAI's text embedding models",
                    "requires_api_key": True,
                    "config_schema": {
                        "api_key": {
                            "type": "string",
                            "required": True,
                            "description": "Your OpenAI API key",
                        },
                        "model": {
                            "type": "string",
                            "required": True,
                            "description": "Model ID to use for embeddings",
                            "default": "text-embedding-ada-002",
                        },
                    },
                },
                "huggingface": {
                    "name": "Hugging Face Embeddings",
                    "description": "Approved Hugging Face sentence-transformers embedding models",
                    "requires_api_key": True,
                    "config_schema": {
                        "api_key": {
                            "type": "string",
                            "required": True,
                            "description": "Your Hugging Face API key",
                        },
                        "model": {
                            "type": "string",
                            "required": True,
                            "description": approved_huggingface_models,
                            "default": "sentence-transformers/all-mpnet-base-v2",
                        },
                    },
                },
                # Model serving has no sentence_transformers servable (it
                # answers 404 for every model), so the entry must not claim
                # any model works. Kept, with its default, for API clients.
                "sentence_transformers": {
                    "name": "Sentence Transformers",
                    "description": (
                        "Sentence Transformers embeddings are not available on "
                        "this server. Use Hugging Face Embeddings instead."
                    ),
                    "requires_api_key": False,
                    "config_schema": {
                        "model": {
                            "type": "string",
                            "required": True,
                            "description": (
                                "Sentence Transformers models are not available "
                                "on this server; no model loads for this type."
                            ),
                            "default": "all-mpnet-base-v2",
                        }
                    },
                },
            }

            # Prefer the generated route's path parameter and keep the legacy
            # query parameter form working for direct callers.
            embedding_type = kwargs.get("type") or request.query_params.get("type")
            if embedding_type:
                if embedding_type not in embeddings_list:
                    return self._gm.bad_request(
                        f"Invalid embedding type: {embedding_type}"
                    )
                return self._gm.success_response(
                    {"embedding": embeddings_list[embedding_type]}
                )

            return self._gm.success_response({"embeddings": embeddings_list})

        except Exception as e:
            logger.exception(f"Error in fetching embeddings: {str(e)}")
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_GET_EMBEDDINGS")
            )


class FeedbackViewSet(viewsets.ModelViewSet):
    serializer_class = FeedbackSerializer
    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    def get_queryset(self):
        return _request_feedback_queryset(self.request).select_related(
            "user", "user_eval_metric", "eval_template"
        )

    def _resolve_feedback_relations(self, request, validated_data, instance=None):
        metric_provided = "user_eval_metric" in validated_data
        metric = (
            validated_data.get("user_eval_metric")
            if metric_provided
            else getattr(instance, "user_eval_metric", None)
        )
        source = validated_data.get("source", getattr(instance, "source", None))
        source_id = validated_data.get(
            "source_id", getattr(instance, "source_id", None)
        )
        row_id = validated_data.get("row_id", getattr(instance, "row_id", None))

        scoped_metric = None
        if metric is not None:
            try:
                scoped_metric = (
                    _request_user_eval_metric_queryset(request)
                    .select_related("template", "dataset")
                    .filter(pk=metric.pk)
                    .first()
                )
            except (ValidationError, ValueError):
                return None, self._gm.not_found("Eval not found")
            if scoped_metric is None:
                return None, self._gm.not_found("Eval not found")

        source_column = None
        column_feedback_sources = {
            FeedbackSourceChoices.DATASET.value,
            FeedbackSourceChoices.EXPERIMENT.value,
        }
        if source in column_feedback_sources:
            if not source_id:
                return None, self._gm.bad_request("Feedback source_id is required")
            try:
                source_column = (
                    _request_column_queryset(request)
                    .select_related("dataset")
                    .filter(pk=source_id)
                    .first()
                )
            except (ValidationError, ValueError):
                return None, self._gm.not_found("Feedback source column not found")
            if source_column is None:
                return None, self._gm.not_found("Feedback source column not found")

            if (
                source == FeedbackSourceChoices.DATASET.value
                and scoped_metric is not None
                and source_column.dataset_id != scoped_metric.dataset_id
            ):
                return None, self._gm.bad_request(
                    "Feedback source column must belong to the eval metric dataset"
                )

            if row_id:
                try:
                    row_exists = (
                        _request_row_queryset(request, dataset=source_column.dataset)
                        .filter(pk=row_id)
                        .exists()
                    )
                except (ValidationError, ValueError):
                    return None, self._gm.not_found("Feedback row not found")
                if not row_exists:
                    return None, self._gm.not_found("Feedback row not found")

        return (
            {
                "metric_provided": metric_provided,
                "scoped_metric": scoped_metric,
                "source_column": source_column,
            },
            None,
        )

    # Schema only: the static envelope analysis (tfc/utils/success_envelope.py)
    # cannot follow the tuple-unpacked error_response, so declare the
    # success_response() envelope (HTTP 200) this action answers.
    @swagger_auto_schema(success_envelope=True)
    def create(self, request, *args, **kwargs):
        try:
            serializer = self.get_serializer(data=request.data)
            serializer.is_valid(raise_exception=True)
            relations, error_response = self._resolve_feedback_relations(
                request, serializer.validated_data
            )
            if error_response is not None:
                return error_response

            save_kwargs = {
                "user": request.user,
                "organization": _request_organization(request),
                "workspace": getattr(request, "workspace", None),
            }
            if relations["scoped_metric"] is not None:
                save_kwargs["user_eval_metric"] = relations["scoped_metric"]
                save_kwargs["eval_template"] = relations["scoped_metric"].template

            feedback = serializer.save(
                **save_kwargs,
            )

            return self._gm.success_response({"id": feedback.id})

        except (serializers.ValidationError, ValidationError):
            return self._gm.bad_request(get_error_message("FAILED_TO_CREATE_FEEDBACK"))
        except Exception as e:
            logger.exception(f"Error in lsubmitting the feedback: {str(e)}")
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_CREATE_FEEDBACK")
            )

    def update(self, request, *args, **kwargs):
        partial = kwargs.pop("partial", False)
        try:
            instance = self.get_object()
            serializer = self.get_serializer(
                instance, data=request.data, partial=partial
            )
            serializer.is_valid(raise_exception=True)
            relations, error_response = self._resolve_feedback_relations(
                request, serializer.validated_data, instance=instance
            )
            if error_response is not None:
                return error_response

            save_kwargs = {}
            if relations["metric_provided"]:
                save_kwargs["user_eval_metric"] = relations["scoped_metric"]
                save_kwargs["eval_template"] = (
                    relations["scoped_metric"].template
                    if relations["scoped_metric"] is not None
                    else None
                )
            feedback = serializer.save(**save_kwargs)
            return Response(self.get_serializer(feedback).data)
        except Http404:
            raise
        except (serializers.ValidationError, ValidationError):
            return self._gm.bad_request(get_error_message("FAILED_TO_CREATE_FEEDBACK"))
        except Exception as e:
            logger.exception(f"Error in updating the feedback: {str(e)}")
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_CREATE_FEEDBACK")
            )

    def partial_update(self, request, *args, **kwargs):
        kwargs["partial"] = True
        return self.update(request, *args, **kwargs)

    @swagger_auto_schema(
        method="get",
        responses={200: FeedbackTemplateResponseSerializer},
    )
    @action(detail=False, methods=["GET"])
    def get_template(self, request):
        """
        Get evaluation template details based on user_eval_metric_id.
        """
        user_eval_metric_id = request.query_params.get("user_eval_metric_id")

        if not user_eval_metric_id:
            return self._gm.bad_request(
                get_error_message("USER_EVAL_METRIC_ID_REQUIRED")
            )

        try:
            user_eval_metric = (
                _request_user_eval_metric_queryset(request)
                .select_related("template")
                .filter(id=user_eval_metric_id)
                .first()
            )
        except (ValidationError, ValueError):
            user_eval_metric = None

        if user_eval_metric is None:
            return self._gm.bad_request(
                get_error_message("MISSING_USER_EVAL_METRIC_ID")
            )

        eval_template = user_eval_metric.template

        if not eval_template:
            return self._gm.not_found(get_error_message("EVAL_TEMP_NOT_FOUND"))

        try:
            template_data = resolve_feedback_template_data(
                user_eval_metric, eval_template
            )
            return self._gm.success_response(template_data)

        except UserEvalMetric.DoesNotExist:
            return self._gm.bad_request(get_error_message("USER_EVAL_METRIC_NOT_EXIST"))
        except Exception as e:
            logger.exception(f"Error in fetching the user eval metric: {str(e)}")
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_GET_USER_EVAL_METRIC")
            )

    @action(detail=False, methods=["POST"], url_path="submit-feedback")
    def submit_feedback_action(self, request):
        """
        Submit feedback action for re-tuning or re-calculating metrics
        """
        try:
            action_type = request.data.get("action_type")
            feedback_id = request.data.get("feedback_id")
            user_eval_metric_id = request.data.get("user_eval_metric_id")
            value = request.data.get("value") if request.data.get("value") else None
            explanation = (
                request.data.get("explanation")
                if request.data.get("explanation")
                else None
            )

            if not action_type or not user_eval_metric_id or not feedback_id:
                return self._gm.bad_request(
                    get_error_message("MISSING_METRIC_ID_FEEDBACK_ID_AND_ACTION_TYPE")
                )

            # Validate action type
            valid_actions = [
                "retune",
                "recalculate_row",
                "recalculate_dataset",
                "retune_recalculate",
            ]
            if action_type not in valid_actions:
                return self._gm.bad_request(
                    f"Invalid action_type. Must be one of: {', '.join(valid_actions)}"
                )

            try:
                feedback = (
                    self.get_queryset()
                    .select_related("user_eval_metric", "user_eval_metric__dataset")
                    .filter(id=feedback_id)
                    .first()
                )
            except (ValidationError, ValueError):
                feedback = None
            if feedback is None:
                return self._gm.not_found("Feedback not found")

            feedback.action_type = action_type

            row_id = str(feedback.row_id) if feedback.row_id else None

            try:
                eval_column = (
                    _request_column_queryset(request)
                    .select_related("dataset")
                    .filter(id=feedback.source_id)
                    .first()
                )
            except (ValidationError, ValueError):
                eval_column = None
            if eval_column is None:
                return self._gm.not_found("Feedback source column not found")

            dataset = eval_column.dataset
            try:
                user_eval_metric = (
                    _request_user_eval_metric_queryset(request)
                    .select_related("template", "dataset")
                    .filter(id=user_eval_metric_id)
                    .first()
                )
            except (ValidationError, ValueError):
                user_eval_metric = None
            if user_eval_metric is None:
                return self._gm.bad_request(
                    get_error_message("MISSING_USER_EVAL_METRIC_ID")
                )
            from model_hub.services.external_metrics import (
                external_template_refusal,
            )

            # Every action re-runs or re-tunes the metric on the server.
            refusal = external_template_refusal(user_eval_metric.template)
            if refusal:
                return self._gm.bad_request(refusal)
            if (
                feedback.user_eval_metric_id is not None
                and feedback.user_eval_metric_id != user_eval_metric.id
            ):
                return self._gm.bad_request(
                    "Feedback does not belong to the requested eval metric"
                )
            if row_id:
                try:
                    row_exists = (
                        _request_row_queryset(request, dataset=dataset)
                        .filter(id=row_id)
                        .exists()
                    )
                except (ValidationError, ValueError):
                    row_exists = False
                if not row_exists:
                    return self._gm.not_found("Feedback row not found")

            feedback.user_eval_metric = user_eval_metric
            feedback.eval_template = user_eval_metric.template
            feedback.value = value if value else feedback.value
            feedback.explanation = explanation if explanation else feedback.explanation
            feedback.save()
            # get_fewshots = RAG()
            embedding_manager = EmbeddingManager()
            # Get all cells for this row
            row_cells = Cell.objects.filter(
                row_id=feedback.row_id, dataset_id=dataset.id, deleted=False
            ).select_related("column")

            # Initialize row data
            row_dict = {}

            # Add cell values for this feedback
            for cell in row_cells:
                column_id = str(cell.column.id)
                if column_id != str(eval_column.id):
                    row_dict[column_id] = cell.value
                    if cell.column.name:
                        row_dict[cell.column.name] = cell.value

            # Add feedback information
            row_dict["feedback_comment"] = feedback.explanation
            row_dict["feedback_value"] = feedback.value
            row_dict["feedback_id"] = str(feedback.id)
            futureagi_eval = (
                True
                if user_eval_metric.template.config.get("eval_type_id")
                in FUTUREAGI_EVAL_TYPES
                else False
            )
            runner = EvaluationRunner(
                user_eval_metric.template.config.get("eval_type_id"),
                format_output=True,
                futureagi_eval=futureagi_eval,
            )
            source_config = {
                "reference_id": str(user_eval_metric.id),
                "dataset_id": str(user_eval_metric.dataset.id),
                "row_id": str(feedback.row_id),
                "feedback_id": str(feedback.id),
                "value": feedback.value,
                "explanation": feedback.explanation,
            }

            required_field, mapping = runner._get_required_fields_and_mappings(
                user_eval_metric=user_eval_metric
            )
            # print(required_field,"required_field12*****")
            # print(mapping,"mapping12*****")
            embedding_manager.parallel_process_metadata(
                eval_id=user_eval_metric.template.id,
                metadatas=row_dict,
                inputs_formater=required_field,
                organization_id=dataset.organization.id,
                workspace_id=dataset.workspace.id if dataset.workspace else None,
            )
            embedding_manager.close()
            # Handle different action types
            if action_type == "retune":
                message = "Metric queued for retuning"

            elif action_type == "recalculate_row":
                if not row_id:
                    return self._gm.bad_request(get_error_message("ROW_ID_MISSING"))

                # Prepare data for batch processing
                evaluation_data = {
                    "metric_ids": [user_eval_metric_id],
                    "row_ids": [row_id],
                    "source": "feedback",
                    "source_id": user_eval_metric.template.id,
                    "source_config": source_config,
                    "column_source_id": eval_column.source_id,
                    "column_source": eval_column.source,
                    "column": eval_column.id,
                    "feedback_id": feedback.id,
                }

                # Run all evaluations in a single async task
                run_evaluation_task.apply_async(args=(evaluation_data,))

                message = "Row queued for recalculation"

            else:  # recalculate_dataset
                if eval_column.source == SourceChoices.OPTIMISATION_EVALUATION.value:
                    _request_user_eval_metric_queryset(request).filter(
                        id=user_eval_metric_id,
                    ).update(status=StatusType.OPTIMIZATION_EVALUATION.value)
                    Cell.objects.filter(
                        dataset=dataset,
                        column__dataset=dataset,
                        column__source_id=eval_column.source_id,
                        deleted=False,
                    ).update(status=CellStatus.RUNNING.value)

                else:
                    _request_user_eval_metric_queryset(request).filter(
                        id=user_eval_metric_id,
                    ).update(status=StatusType.NOT_STARTED.value)
                    column = (
                        _request_column_queryset(request)
                        .filter(source_id=user_eval_metric_id)
                        .first()
                    )
                    if column is None:
                        return self._gm.not_found("Evaluation column not found")
                    Cell.objects.filter(
                        dataset=column.dataset,
                        column__dataset=column.dataset,
                        column__source_id__in=[
                            user_eval_metric_id,
                            f"{column.id}-sourceid-{user_eval_metric_id}",
                        ],
                        deleted=False,
                    ).update(status=CellStatus.RUNNING.value)

                message = "Dataset queued for recalculation"

            return self._gm.success_response(
                {
                    "message": message,
                    "action_type": action_type,
                    "user_eval_metric_id": str(user_eval_metric_id),
                }
            )

        except Exception as e:
            logger.exception(f"Error in submitting the feedback: {str(e)}")
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_CREATE_FEEDBACK")
            )

    @swagger_auto_schema(
        responses={200: FeedbackDetailsResponseSerializer, **MODEL_HUB_ERROR_RESPONSES}
    )
    @action(detail=False, methods=["GET"], url_path="get-feedback-details")
    def get_feedback_details(self, request):
        """
        Get feedback details based on filters like user_eval_metric_id, row_id, etc.
        """
        try:
            # Get filter parameters
            user_eval_metric_id = request.query_params.get("user_eval_metric_id")
            row_id = request.query_params.get("row_id")

            # Build base queryset
            queryset = _request_feedback_queryset(request).select_related("user")

            # Apply filters if provided
            if user_eval_metric_id:
                queryset = queryset.filter(user_eval_metric_id=user_eval_metric_id)
            if row_id:
                queryset = queryset.filter(row_id=row_id)

            # Order by most recent first
            queryset = queryset.order_by("-created_at")

            # Serialize the feedback data
            feedback_data = []
            for feedback in queryset:
                feedback_info = {
                    "id": str(feedback.id),
                    # 'user': {
                    #     'id': str(feedback.user.id),
                    #     'email': feedback.user.email,
                    #     'name': f"{feedback.user.first_name} {feedback.user.last_name}".strip()
                    # },
                    "value": feedback.value,
                    "comment": feedback.explanation,
                    "created_at": feedback.created_at.isoformat(),
                    "action_type": feedback.action_type,
                }
                feedback_data.append(feedback_info)

            return self._gm.success_response(
                {"feedback": feedback_data, "total_count": len(feedback_data)}
            )

        except Exception as e:
            logger.exception(f"Error in fetching the feedbacks: {str(e)}")
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_GET_FEEDBACKS")
            )

    @action(detail=False, methods=["GET"], url_path="get-feedback-summary")
    def get_feedback_summary(self, request):
        """
        Get summary statistics for feedback on a specific metric
        """
        try:
            user_eval_metric_id = request.query_params.get("user_eval_metric_id")

            if not user_eval_metric_id:
                return self._gm.bad_request(
                    get_error_message("USER_EVAL_METRIC_ID_REQUIRED")
                )

            try:
                metric_exists = (
                    _request_user_eval_metric_queryset(request)
                    .filter(id=user_eval_metric_id)
                    .exists()
                )
            except (ValidationError, ValueError):
                metric_exists = False
            if not metric_exists:
                return self._gm.bad_request(
                    get_error_message("MISSING_USER_EVAL_METRIC_ID")
                )

            # Get all feedback for this metric
            feedback_qs = _request_feedback_queryset(request).filter(
                user_eval_metric_id=user_eval_metric_id,
            )

            # Calculate summary statistics
            summary = {
                "total_feedback": feedback_qs.count(),
                "unique_users": feedback_qs.values("user").distinct().count(),
                "action_types": {
                    "retune": feedback_qs.filter(action_type="retune").count(),
                    "recalculate_row": feedback_qs.filter(
                        action_type="recalculate_row"
                    ).count(),
                    "recalculate_dataset": feedback_qs.filter(
                        action_type="recalculate_dataset"
                    ).count(),
                },
                "status_breakdown": {"pending": 0, "completed": 0, "failed": 0},
                "recent_feedback": [],
            }

            # Add most recent feedback entries
            recent_feedback = feedback_qs.select_related("user").order_by(
                "-created_at"
            )[:5]
            for feedback in recent_feedback:
                feedback_user = feedback.user
                user_name = getattr(feedback_user, "name", "") or getattr(
                    feedback_user, "email", ""
                )
                summary["recent_feedback"].append(
                    {
                        "id": str(feedback.id),
                        "user": user_name,
                        "action_type": feedback.action_type,
                        "created_at": feedback.created_at.isoformat(),
                        "status": None,
                    }
                )

            return self._gm.success_response(summary)

        except Exception as e:
            logger.exception(f"Error in fetching the feedback summary: {str(e)}")
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_GET_FEEDBACK_SUMMARY")
            )


class SingleRowEvaluationView(APIView):
    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    @validated_request(
        request_serializer=SingleRowEvaluationRequestSerializer,
        responses={
            200: SingleRowEvaluationResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
    )
    def post(self, request):
        try:
            request_data = request.validated_data
            # Extract the user_eval_metric_ids and row_ids from the request data
            user_eval_metric_ids = list(
                dict.fromkeys(
                    str(metric_id)
                    for metric_id in request_data.get("user_eval_metric_ids", [])
                )
            )
            row_ids = list(
                dict.fromkeys(str(row_id) for row_id in request_data.get("row_ids", []))
            )
            selected_all_rows = request_data.get("selected_all_rows", False)
            if not user_eval_metric_ids:
                return self._gm.bad_request(
                    get_error_message("USER_EVAL_METRIC_IDs_REQUIRED")
                )

            eval_metrics = list(
                _request_user_eval_metric_queryset(request)
                .filter(id__in=user_eval_metric_ids)
                .select_related("dataset")
            )
            if {str(metric.id) for metric in eval_metrics} != set(user_eval_metric_ids):
                return self._gm.not_found("Eval not found")

            from model_hub.services.external_metrics import external_execution_refusal

            refusal = external_execution_refusal(
                user_eval_metric_ids,
                queryset=_request_user_eval_metric_queryset(request),
            )
            if refusal:
                return self._gm.bad_request(refusal)

            dataset_ids = {metric.dataset_id for metric in eval_metrics}
            if len(dataset_ids) != 1:
                return self._gm.bad_request(
                    "All eval metrics must belong to the same dataset."
                )
            from model_hub.utils.eval_validators import validate_metric_required_mapping

            for metric in eval_metrics:
                try:
                    validate_metric_required_mapping(metric)
                except ValueError as err:
                    return self._gm.bad_request(str(err))

            dataset = eval_metrics[0].dataset

            if not row_ids and not selected_all_rows:
                return self._gm.bad_request(get_error_message("MISSING_ROW_IDS"))

            if selected_all_rows:
                if row_ids and len(row_ids) > 0:
                    excluded_row_ids = set(
                        map(
                            str,
                            Row.objects.filter(
                                dataset=dataset, deleted=False, id__in=row_ids
                            ).values_list("id", flat=True),
                        )
                    )
                    if excluded_row_ids != set(row_ids):
                        return self._gm.not_found("Row not found")
                    row_ids = list(
                        map(
                            str,
                            Row.objects.filter(dataset=dataset, deleted=False)
                            .exclude(id__in=row_ids)
                            .values_list("id", flat=True),
                        )
                    )
                else:
                    row_ids = list(
                        map(
                            str,
                            Row.objects.filter(
                                dataset=dataset, deleted=False
                            ).values_list("id", flat=True),
                        )
                    )
                if not row_ids:
                    return self._gm.bad_request(get_error_message("MISSING_ROW_IDS"))
            else:
                scoped_row_ids = set(
                    map(
                        str,
                        Row.objects.filter(
                            dataset=dataset, deleted=False, id__in=row_ids
                        ).values_list("id", flat=True),
                    )
                )
                if scoped_row_ids != set(row_ids):
                    return self._gm.not_found("Row not found")

            # Prepare data for batch processing
            evaluation_data = {"metric_ids": user_eval_metric_ids, "row_ids": row_ids}

            Cell.objects.filter(
                dataset=dataset,
                row_id__in=row_ids,
                column__dataset=dataset,
                column__source_id__in=user_eval_metric_ids,
                deleted=False,
            ).update(status=CellStatus.RUNNING.value, value=None, value_infos={})

            # Run all evaluations in a single async task
            run_evaluation_task.apply_async(args=(evaluation_data,))

            return self._gm.success_response(
                {"success": "Evaluations queued for processing."}
            )
        except Exception as e:
            logger.exception(f"Error in evaluation of row: {str(e)}")
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_EVALUATE_ROW")
            )


def _run_dataset_evaluation_row(metric_id, row_id, runner_args):
    """Keep initialization and all mutable runner state inside one row's future.

    Returns True when the usage limiter declined the row.
    """
    close_old_connections()
    try:
        row_args = dict(runner_args)
        row_args["source_configs"] = copy.deepcopy(row_args.get("source_configs") or {})
        # The task owns the metric lifecycle. A queued row must not reset a
        # stopped metric to RUNNING when its worker eventually starts.
        runner = EvaluationRunner(
            user_eval_metric_id=metric_id, update_metric_status=False, **row_args
        )
        if row_args.get("is_only_eval"):
            # A first run of selected rows creates the score column here. The
            # dataset lock serializes that create, so concurrent rows share one
            # column, and other rows are never reset.
            runner.prepare_selected_row_column()
        return runner.run_evaluation_for_row(row_id)
    finally:
        close_old_connections()


def _refresh_task_connection(*, force=False):
    """Replace the task thread's idle or broken connection before it writes.

    The task thread waits while row futures run, so its pooled connection may
    have been dropped, or a previous write may have broken it. ``force`` also
    drops a connection that still looks usable, so a retry never reuses the
    session a write just failed on. Never drop a connection that holds a
    caller's transaction.
    """
    if connection.in_atomic_block:
        return
    if force:
        connection.close()
    else:
        close_old_connections()


def _finish_failed_rerun_rows(metric_id, row_ids, column_id):
    """Best-effort terminal write for failed rows.

    A failed write is retried once on a fresh connection: a dropped session or
    a lock timeout would otherwise leave the rows RUNNING, with the previous
    run's reason. One failed write must not stop the task from finishing other
    rows or recording the status of other metrics, so errors are logged, not
    raised. Callers count the rows failed before calling, so a write that
    never lands still reports the metric FAILED.
    """
    from model_hub.utils.eval_cell_status import mark_rerun_cells_failed

    log_context = {
        "metric_id": str(metric_id),
        "row_ids": [str(row_id) for row_id in row_ids],
    }
    _refresh_task_connection()
    for attempt in (1, 2):
        try:
            mark_rerun_cells_failed(metric_id, row_ids, column_id=column_id)
            return
        except Exception:
            if attempt == 1:
                logger.warning(
                    "dataset_rerun_failed_rows_mark_retry",
                    **log_context,
                    exc_info=True,
                )
            else:
                logger.exception("dataset_rerun_failed_rows_not_marked", **log_context)
            # The failed write may have broken the connection; the retry,
            # later metrics and status updates in this task need a usable one.
            _refresh_task_connection(force=True)


# What a Stop writes to the metric (see is_user_eval_stopped). Settling a
# rerun never overwrites it.
_STOPPED_METRIC_STATUSES = (StatusType.ERROR.value, StatusType.CANCELLED.value)


@temporal_activity(time_limit=3600, queue="tasks_s")
def run_evaluation_task(evaluation_data):
    metric_ids = evaluation_data["metric_ids"]
    row_ids = evaluation_data["row_ids"]
    target_column_id = (
        evaluation_data.get("column")
        if evaluation_data.get("column_source")
        == SourceChoices.OPTIMISATION_EVALUATION.value
        else None
    )
    try:
        logger.info("-----INSIDE run_evaluation_task -----")

        # Backstop: never run, or write a status to, an external
        # metric. The views refuse them first; this covers any other caller.
        from model_hub.models.evals_metric import EXTERNAL_EVAL_TYPE

        external_ids = {
            str(metric_id)
            for metric_id in UserEvalMetric.all_objects.filter(
                id__in=metric_ids, template__eval_type=EXTERNAL_EVAL_TYPE
            ).values_list("id", flat=True)
        }
        if external_ids:
            logger.warning(
                "run_evaluation_task_skipped_external_metrics",
                metric_ids=sorted(external_ids),
            )
            metric_ids = [
                metric_id
                for metric_id in metric_ids
                if str(metric_id) not in external_ids
            ]
            if not metric_ids:
                return

        from evaluations.engine.version_switch import (
            build_from_version_enabled,
            resolve_version_for_tracking,
        )

        # Update status for all metrics. Only join pinned_version when building
        # from saved versions is enabled so switch-off version-table outages
        # stay inside resolve_version_for_tracking.
        metric_related = (
            ("template", "pinned_version")
            if build_from_version_enabled()
            else ("template",)
        )
        metrics = UserEvalMetric.objects.filter(id__in=metric_ids).select_related(
            *metric_related
        )
        metric_map = {str(metric.id): metric for metric in list(metrics)}
        metrics.update(status=StatusType.RUNNING.value)

        refusal_column_ids = None
        if (
            evaluation_data.get("column_source", "")
            == SourceChoices.OPTIMISATION_EVALUATION.value
        ):
            Cell.objects.filter(
                row_id__in=row_ids,
                column_id=evaluation_data.get("column"),
                deleted=False,
            ).update(status=CellStatus.RUNNING.value)
            optimize = OptimizationDataset.objects.filter(
                id=evaluation_data.get("column_source_id").split("-sourceid-")[0]
            ).first()
            col = Column.objects.filter(id=evaluation_data.get("column")).first()
            refusal_column_ids = [col.id] if col is not None else []
            args = {
                "optimize": optimize,
                "source": evaluation_data.get("source", None),
                "source_id": evaluation_data.get("source_id", None),
                "column": col,
            }
        else:
            # Mark existing cells as running
            Cell.objects.filter(
                row_id__in=row_ids, column__source_id__in=metric_ids, deleted=False
            ).update(
                status=CellStatus.RUNNING.value, value=None, value_infos=json.dumps({})
            )
            args = {
                "is_only_eval": True,
                "source": evaluation_data.get("source", None),
                "source_id": evaluation_data.get("source_id", None),
                "source_configs": {
                    "feedback_id": str(evaluation_data.get("feedback_id", None))
                },
            }

        futures = {}
        failed_metric_ids = set()
        blocked_metric_ids = set()
        success_counts: defaultdict[str, int] = defaultdict(int)
        # Rows of each metric the usage limiter declined.
        declined_counts: defaultdict[str, int] = defaultdict(int)
        reporting_inputs: dict[str, tuple[Any, Any]] = {}
        with ThreadPoolExecutor(max_workers=5) as executor:
            for metric_id in metric_ids:
                metric = metric_map.get(str(metric_id))
                # All of this metric's setup, including the lazy organization and
                # dataset loads, stays in this try. A database error there fails
                # only this metric and finishes its cells instead of leaving the
                # executor block, where the outer handler would relabel every
                # metric FAILED and strand this metric's cells as RUNNING.
                stamped_version = None
                try:
                    if metric:
                        # Load what completion reporting needs before fan-out,
                        # ahead of the usage-limited early exit. Read after
                        # fan-out, a failed lazy load drops the metric's
                        # completion event.
                        organization, dataset = metric.organization, metric.dataset
                        reporting_inputs[str(metric_id)] = (organization, dataset)
                        # Resolve the version once, before the limit check: row
                        # runners execute it, so the check goes by its model.
                        try:
                            stamped_version = (
                                EvalTemplateVersion.objects.resolve_for_metric(metric)
                            )
                        except Exception:
                            logger.warning(
                                "version_tracking_failed",
                                path="dataset_batch_eval",
                                metric_id=str(metric_id),
                                exc_info=True,
                            )
                        try:
                            from ee.usage.services.metering import check_usage
                        except ImportError:
                            check_usage = None

                        if check_usage is not None:
                            try:
                                from evaluations.engine.instance import (
                                    charged_model_for_metric,
                                    pinned_run_choice,
                                )
                            except ImportError:
                                from model_hub._compat.ext_symbols import (
                                    charged_model_for_metric,
                                    pinned_run_choice,
                                )

                            # Limit-checked as the model that runs: the stamped
                            # version's model for row runners, else (a composite
                            # run) a live pin's model or the metric's own model.
                            charged_model = charged_model_for_metric(metric)
                            if (
                                stamped_version is not None
                                and metric.template.template_type != "composite"
                            ):
                                version_model, _ = pinned_run_choice(
                                    metric.template,
                                    version_number=stamped_version.version_number,
                                    model=metric.model,
                                    runtime_config=metric.config,
                                    organization_id=str(organization.id),
                                )
                                charged_model = version_model or metric.model
                            api_call_type = _get_api_call_type(
                                charged_model or ModelChoices.TURING_LARGE.value
                            )
                            # Can only remove the Jev label from what the
                            # column gives.
                            api_call_type = _without_unconfigured_jev_label(
                                api_call_type,
                                charged_model,
                                metric.template,
                                metric.config,
                            )
                            usage_check = check_usage(
                                str(organization.id), api_call_type
                            )
                            if not usage_check.allowed:
                                from model_hub.tasks.user_evaluation import (
                                    _mark_cells_usage_limit_error,
                                )

                                UserEvalMetric.objects.filter(id=metric_id).update(
                                    status=StatusType.FAILED.value
                                )
                                blocked_metric_ids.add(str(metric_id))
                                _mark_cells_usage_limit_error(
                                    metric,
                                    usage_check,
                                    row_ids=row_ids,
                                    prepare_result_columns=args.get(
                                        "is_only_eval", False
                                    ),
                                    result_column_ids=refusal_column_ids,
                                )
                                logger.warning(
                                    "dataset_eval_rerun_usage_limit_exceeded",
                                    eval_id=str(metric_id),
                                    reason=usage_check.reason,
                                )
                                continue

                        properties = get_mixpanel_properties(
                            org=organization,
                            eval=metric,
                            source=evaluation_data.get("source"),
                            dataset=dataset,
                            count=len(row_ids),
                        )
                        track_mixpanel_event(
                            MixpanelEvents.EVAL_RUN_STARTED.value, properties
                        )
                    # Never turn an empty selection into a full composite run.
                    if not row_ids:
                        continue
                    # Resolve execution version and metadata together, but never
                    # share a mutable runner between concurrent rows.
                    runner_args = dict(args)
                    if not runner_args.get("source"):
                        runner_args["source"] = "dataset_evaluation"
                    if not runner_args.get("source_id"):
                        runner_args["source_id"] = metric.template.id
                    runner_source_configs = dict(
                        runner_args.get("source_configs") or {}
                    )
                    if metric.dataset_id:
                        runner_source_configs.setdefault(
                            "dataset_id", str(metric.dataset_id)
                        )
                    runner_source_configs.setdefault("source", "dataset")
                    # Stamp which eval version will run — pinned wins, else
                    # the template default (resolve_for_metric).
                    from functools import partial

                    lookup_failed: list[bool] = []
                    version = resolve_version_for_tracking(
                        partial(EvalTemplateVersion.objects.resolve_for_metric, metric),
                        path="views.develop_dataset.run_evaluation_task",
                        pinned=bool(getattr(metric, "pinned_version_id", None)),
                        on_failure=partial(lookup_failed.append, True),
                        metric_id=str(metric_id),
                    )
                    if lookup_failed:
                        # Logged once here; every row retries the lookup.
                        runner_args["log_version_lookup_failure"] = False
                    if version:
                        # Row runners execute the version stamped here, so a
                        # version activated or pinned mid-batch never reaches
                        # rows still queued. A composite run keeps only a live
                        # pin as a version: unpinned, it runs its current
                        # definition and the default stamps it.
                        stamped_version_number = version.version_number
                        if version.id == metric.pinned_version_id and not getattr(
                            version, "deleted", False
                        ):
                            runner_args["version_number"] = version.version_number
                        runner_source_configs.setdefault("version_id", str(version.id))
                        runner_source_configs.setdefault(
                            "version_number", version.version_number
                        )
                    runner_args["source_configs"] = runner_source_configs

                    if metric.template.template_type == "composite":
                        from model_hub.tasks.composite_runner import (
                            CompositeEvaluationRunner,
                        )

                        # One composite run covers every selected row and
                        # finishes its own rows when it fails.
                        evaluation_runner = CompositeEvaluationRunner(
                            user_eval_metric_id=metric_id, **runner_args
                        )
                        future = executor.submit(
                            wrap_for_thread(evaluation_runner.run_prompt),
                            row_ids=row_ids,
                        )
                        futures[future] = (metric_id, list(row_ids), True)
                        continue

                    stamped_version_number = (
                        stamped_version.version_number
                        if stamped_version is not None
                        else None
                    )
                    if stamped_version_number is not None:
                        runner_args["version_number"] = stamped_version_number
                    for row_id in row_ids:
                        future = executor.submit(
                            wrap_for_thread(_run_dataset_evaluation_row),
                            metric_id,
                            row_id,
                            runner_args,
                        )
                        futures[future] = (metric_id, [row_id], False)

                except Exception:
                    logger.exception(
                        "dataset_rerun_metric_setup_failed",
                        metric_id=str(metric_id),
                    )
                    failed_metric_ids.add(str(metric_id))
                    _finish_failed_rerun_rows(metric_id, row_ids, target_column_id)

            # Keep row/metric identity so a failed row is finished on its own
            # and never marks a sibling row's result as failed.
            for future in as_completed(futures):
                metric_id, future_row_ids, composite = futures[future]
                try:
                    # True means the usage limiter declined the row.
                    if future.result() is True:
                        declined_counts[str(metric_id)] += 1
                    success_counts[str(metric_id)] += len(future_row_ids)
                except Exception:
                    logger.exception(
                        "dataset_rerun_row_failed",
                        metric_id=str(metric_id),
                        row_ids=[str(row_id) for row_id in future_row_ids],
                    )
                    failed_metric_ids.add(str(metric_id))
                    if not composite:
                        _finish_failed_rerun_rows(
                            metric_id, future_row_ids, target_column_id
                        )

        # A metric whose every row the usage limiter declined did not succeed;
        # each cell holds the reason.
        for metric_id, declined_rows in declined_counts.items():
            if row_ids and declined_rows == len(row_ids):
                logger.warning(
                    "dataset_eval_rerun_usage_declined",
                    eval_id=metric_id,
                    declined_rows=declined_rows,
                )
                failed_metric_ids.add(metric_id)

        # Record final statuses before reporting: every row has finished, so an
        # analytics failure must not relabel completed metrics as FAILED.
        # Settle execution outcomes without overwriting Stop (ERROR/CANCELLED)
        # or a usage refusal.
        _refresh_task_connection()
        if failed_metric_ids:
            UserEvalMetric.objects.filter(id__in=failed_metric_ids).exclude(
                status__in=_STOPPED_METRIC_STATUSES
            ).update(status=StatusType.FAILED.value)
        from django.db.models import Count, Q

        str_metric_ids = [str(metric_id) for metric_id in metric_ids]
        eval_cols = list(
            Column.objects.filter(
                source_id__in=str_metric_ids,
                source=SourceChoices.EVALUATION.value,
                deleted=False,
            )
        )
        if eval_cols:
            # Query via col.id / col.dataset_id directly so we never lazy-load Dataset rows after fan-out.
            col_by_id = {col.id: col for col in eval_cols}
            cell_counts = (
                Cell.objects.filter(
                    column_id__in=list(col_by_id.keys()),
                    dataset_id__in={col.dataset_id for col in eval_cols},
                    deleted=False,
                )
                .values("column_id")
                .annotate(
                    total=Count("id"),
                    passed=Count("id", filter=Q(status=CellStatus.PASS.value)),
                    error=Count("id", filter=Q(status=CellStatus.ERROR.value)),
                )
            )
            counts_by_col = {row["column_id"]: row for row in cell_counts}
            for col in eval_cols:
                counts = counts_by_col.get(col.id)
                if not counts:
                    continue
                total = counts["total"] or 0
                passed = counts["passed"] or 0
                error = counts["error"] or 0
                if total > 0 and passed + error == total:
                    if error == total:
                        col_status = StatusType.FAILED.value
                    elif error > 0:
                        col_status = StatusType.PARTIAL_COMPLETED.value
                    else:
                        col_status = StatusType.COMPLETED.value
                    if col.status != col_status:
                        Column.objects.filter(id=col.id).update(status=col_status)

        completed_metric_ids = [
            metric_id
            for metric_id in metric_ids
            if str(metric_id) not in blocked_metric_ids | failed_metric_ids
        ]

        if completed_metric_ids:
            # This task set RUNNING when it started, so any other status seen
            # now was written by a Stop or by a run that overlapped it, such as
            # a concurrent rerun of other rows whose failed rows are still
            # ERROR. Keep it: the condition is part of the UPDATE, so a racing
            # FAILED or Stop still wins.
            UserEvalMetric.objects.filter(
                id__in=completed_metric_ids, status=StatusType.RUNNING.value
            ).update(status=StatusType.COMPLETED.value)

        for metric_id in metric_ids:
            metric = metric_map.get(str(metric_id))
            if not metric:
                continue
            # Only what setup loaded: a metric whose setup failed before that
            # reports without them rather than reading the database here.
            organization, dataset = reporting_inputs.get(str(metric_id), (None, None))
            try:
                properties = get_mixpanel_properties(
                    eval=metric,
                    org=organization,
                    source=evaluation_data.get("source"),
                    dataset=dataset,
                    count=success_counts[str(metric_id)],
                    failed=len(row_ids) - success_counts[str(metric_id)],
                )
                track_mixpanel_event(
                    MixpanelEvents.EVAL_RUN_COMPLETED.value, properties
                )
            except Exception:
                logger.exception(
                    "dataset_rerun_completion_reporting_failed",
                    metric_id=str(metric_id),
                )
    except Exception as e:
        # Handle exceptions and log errors without overwriting a Stop.
        _refresh_task_connection()
        UserEvalMetric.objects.filter(id__in=metric_ids).exclude(
            status__in=_STOPPED_METRIC_STATUSES
        ).update(status=StatusType.FAILED.value)
        logger.error(f"Error in evaluation task: {str(e)}")


@row_activity_requests
class DuplicateRowsView(APIView):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    @validated_request(
        request_serializer=DuplicateRowsRequestSerializer,
        responses={200: DuplicateRowsResponseSerializer, **MODEL_HUB_ERROR_RESPONSES},
    )
    def post(self, request, dataset_id, *args, **kwargs):
        copied_images = []
        try:
            request_data = request.validated_data
            row_ids = request_data.get("row_ids", [])
            selected_all_rows = request_data.get("selected_all_rows", False)
            num_copies = request_data.get("num_copies", 1)

            if not row_ids and not selected_all_rows:
                return self._gm.bad_request(get_error_message("MISSING_ROW_IDS"))

            if not isinstance(num_copies, int) or num_copies < 1:
                return self._gm.bad_request(
                    get_error_message("NUM_COPIES_NOT_POSITIVE")
                )

            from model_hub.services.dataset_validators import MAX_DUPLICATE_COPIES

            if num_copies > MAX_DUPLICATE_COPIES:
                return self._gm.bad_request(
                    f"Number of copies cannot exceed {MAX_DUPLICATE_COPIES}"
                )

            dataset = _request_dataset_queryset(request).filter(id=dataset_id).first()
            if not dataset:
                return self._gm.not_found("Dataset not found")

            refusal = dataset_import_refusal(dataset)
            if refusal is not None:
                return refusal

            # Get max order to append new rows at the end
            last_row = (
                Row.all_objects.filter(dataset=dataset).order_by("-order").first()
            )
            if last_row:
                max_order = last_row.order
            else:
                max_order = -1

            new_rows = []
            new_cells = []

            if selected_all_rows:
                if row_ids and len(row_ids) > 0:
                    source_rows = Row.objects.exclude(id__in=row_ids).filter(
                        dataset=dataset, deleted=False
                    )
                else:
                    source_rows = Row.objects.filter(dataset=dataset, deleted=False)
            else:
                source_rows = Row.objects.filter(
                    id__in=row_ids, dataset=dataset, deleted=False
                )
                if source_rows.count() != len(row_ids):
                    return self._gm.bad_request(get_error_message("ROW_NOT_FOUND"))

            if log_and_deduct_cost_for_resource_request is not None:
                call_log_row = log_and_deduct_cost_for_resource_request(
                    organization=getattr(request, "organization", None)
                    or request.user.organization,
                    api_call_type=APICallTypeChoices.ROW_ADD.value,
                    config={"total_rows": source_rows.count() * num_copies},
                    workspace=request.workspace,
                )
                if (
                    call_log_row is None
                    or call_log_row.status == APICallStatusChoices.RESOURCE_LIMIT.value
                ):
                    return dataset_row_limit_reached_response(ROW_LIMIT_REACHED_MESSAGE)
                call_log_row.status = APICallStatusChoices.SUCCESS.value
                call_log_row.save()
            source_cells = Cell.objects.filter(
                row__in=source_rows, deleted=False
            ).select_related("column")

            # Group cells by row for efficient processing
            cells_by_row: dict[Any, Any] = {}
            for cell in source_cells:
                if cell.row_id not in cells_by_row:
                    cells_by_row[cell.row_id] = []
                cells_by_row[cell.row_id].append(cell)

            # Create multiple copies
            current_order = max_order + 1
            for source_row in source_rows:
                # Create specified number of copies for each source row
                for _copy_num in range(num_copies):
                    # Create new row
                    new_row = Row(id=uuid.uuid4(), dataset=dataset, order=current_order)
                    new_rows.append(new_row)
                    current_order += 1

                    # Create new cells for this row
                    if source_row.id in cells_by_row:
                        for source_cell in cells_by_row[source_row.id]:
                            new_cells.append(
                                Cell(
                                    id=uuid.uuid4(),
                                    dataset=dataset,
                                    column=source_cell.column,
                                    row=new_row,
                                    value=source_cell.value,
                                    value_infos=(
                                        source_cell.value_infos
                                        if source_cell.value_infos
                                        else json.dumps({})
                                    ),
                                    status=source_cell.status,
                                )
                            )

            # Each copied image gets its own object and claim; a failed
            # copy keeps nothing.
            with transaction.atomic():
                image_claims = import_image_slots.copy_slot_objects(
                    new_cells, dataset.organization_id, copied_images
                )
                Row.objects.bulk_create(new_rows)
                Cell.objects.bulk_create(new_cells)
                ImportImageSlotClaim.objects.bulk_create(image_claims)
            copied_images.clear()

            return self._gm.success_response(
                {
                    "message": "Rows duplicated successfully",
                    "source_rows": len(source_rows),
                    "copies_per_row": num_copies,
                    "total_new_rows": len(new_rows),
                    "new_row_ids": [str(row.id) for row in new_rows],
                }
            )

        except Exception as e:
            import_image_slots.remove_copied_objects(copied_images)
            logger.exception(f"Error in duplication of row: {str(e)}")
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_DUPLICATE_ROW")
            )


@row_activity_requests
class DuplicateDatasetView(APIView):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    @validated_request(
        request_serializer=DuplicateDatasetRequestSerializer,
        responses={
            200: DuplicateDatasetResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
            503: DatasetLimitCheckFailedErrorSerializer,
        },
    )
    @transaction.atomic
    def post(self, request, dataset_id, *args, **kwargs):
        copied_images = []
        try:
            request_data = request.validated_data
            new_name = request_data.get("name")
            row_ids = request_data.get("row_ids", [])
            selected_all_rows = request_data.get("selected_all_rows", False)
            if not new_name:
                return self._gm.bad_request(
                    get_error_message("MISSING_NEW_DATASET_NAME")
                )

            source_dataset = (
                _request_dataset_queryset(request).filter(id=dataset_id).first()
            )
            if not source_dataset:
                return self._gm.not_found("Dataset not found")
            refusal = dataset_import_refusal(source_dataset)
            if refusal is not None:
                return refusal

            if selected_all_rows:
                if row_ids:
                    source_rows = Row.objects.exclude(id__in=row_ids).filter(
                        dataset=source_dataset, deleted=False
                    )
                else:
                    source_rows = Row.objects.filter(
                        dataset=source_dataset, deleted=False
                    )
            else:
                source_rows = Row.objects.filter(
                    id__in=row_ids, dataset=source_dataset, deleted=False
                )
            source_rows = list(source_rows.order_by("order", "id"))
            if not selected_all_rows and len(source_rows) != len(row_ids):
                return self._gm.bad_request(get_error_message("ROW_NOT_FOUND"))
            source_row_count = len(source_rows)

            organization = (
                getattr(request, "organization", None) or request.user.organization
            )
            call_log_row_entry = None
            call_log_row = None
            if log_and_deduct_cost_for_resource_request is not None:
                call_log_row_entry = log_and_deduct_cost_for_resource_request(
                    organization=organization,
                    api_call_type=APICallTypeChoices.DATASET_ADD.value,
                    workspace=request.workspace,
                )
                refusal = dataset_add_refusal(call_log_row_entry)
                if refusal is not None:
                    transaction.set_rollback(True)
                    return refusal

                call_log_row = log_and_deduct_cost_for_resource_request(
                    organization=organization,
                    api_call_type=APICallTypeChoices.ROW_ADD.value,
                    config={"total_rows": source_row_count},
                    workspace=request.workspace,
                )
                if (
                    call_log_row is None
                    or call_log_row.status == APICallStatusChoices.RESOURCE_LIMIT.value
                ):
                    return dataset_row_limit_reached_response(ROW_LIMIT_REACHED_MESSAGE)

            # Create new dataset with copied attributes
            new_dataset = Dataset.objects.create(
                id=uuid.uuid4(),
                name=new_name,
                organization=source_dataset.organization,
                model_type=source_dataset.model_type,
                column_order=(
                    source_dataset.column_order.copy()
                    if source_dataset.column_order
                    else []
                ),
                column_config=(
                    source_dataset.column_config.copy()
                    if source_dataset.column_config
                    else {}
                ),
                user=request.user,
                workspace=getattr(request, "workspace", None),
            )
            if call_log_row_entry is not None:
                call_log_row_entry.status = APICallStatusChoices.SUCCESS.value
                call_log_row_entry.save()
            if call_log_row is not None:
                call_log_row.status = APICallStatusChoices.SUCCESS.value
                call_log_row.save()

            # Copy columns
            column_id_mapping = {}  # Map old column IDs to new ones
            new_columns = []

            source_columns = Column.objects.filter(
                dataset=source_dataset, deleted=False
            ).exclude(
                source__in=[
                    SourceChoices.EXPERIMENT.value,
                    SourceChoices.EXPERIMENT_EVALUATION.value,
                    SourceChoices.EXPERIMENT_EVALUATION_TAGS.value,
                ]
            )
            for column in source_columns:
                new_column_id = uuid.uuid4()
                column_id_mapping[str(column.id)] = str(new_column_id)

                new_columns.append(
                    Column(
                        id=new_column_id,
                        name=column.name,
                        data_type=column.data_type,
                        source=SourceChoices.OTHERS.value,
                        dataset=new_dataset,
                        deleted=False,
                    )
                )

            Column.objects.bulk_create(new_columns)

            # Update column_order with new column IDs
            new_column_order = []
            new_column_config = {}

            for old_col_id in new_dataset.column_order:
                if old_col_id in column_id_mapping:
                    new_column_order.append(column_id_mapping[old_col_id])
                    if old_col_id in new_dataset.column_config:
                        new_column_config[column_id_mapping[old_col_id]] = (
                            new_dataset.column_config[old_col_id]
                        )

            new_dataset.column_order = new_column_order
            new_dataset.column_config = new_column_config
            new_dataset.save()

            new_rows = []
            new_cells = []

            if log_and_deduct_cost_for_resource_request is not None:
                call_log_row = log_and_deduct_cost_for_resource_request(
                    organization=getattr(request, "organization", None)
                    or request.user.organization,
                    api_call_type=APICallTypeChoices.ROW_ADD.value,
                    config={"total_rows": source_row_count},
                    workspace=request.workspace,
                )
                if (
                    call_log_row is None
                    or call_log_row.status == APICallStatusChoices.RESOURCE_LIMIT.value
                ):
                    transaction.set_rollback(True)
                    return dataset_row_limit_reached_response(ROW_LIMIT_REACHED_MESSAGE)
                call_log_row.status = APICallStatusChoices.SUCCESS.value
                call_log_row.save()
            # Process in batches of 1000 rows
            batch_size = 1000
            for i in range(0, source_row_count, batch_size):
                batch_rows = source_rows[i : i + batch_size]
                row_id_mapping = {}  # Map old row IDs to new ones

                # Create new rows
                for row in batch_rows:
                    new_row_id = uuid.uuid4()
                    row_id_mapping[row.id] = new_row_id
                    new_rows.append(
                        Row(
                            id=new_row_id,
                            dataset=new_dataset,
                            order=row.order,
                            deleted=False,
                        )
                    )

                # Bulk create rows
                Row.objects.bulk_create(new_rows)

                # Get cells for current batch of rows
                batch_cells = Cell.objects.filter(
                    row__in=batch_rows, deleted=False
                ).select_related("column")

                # Create new cells
                for cell in batch_cells:
                    if str(cell.column.id) in column_id_mapping:
                        new_cells.append(
                            Cell(
                                id=uuid.uuid4(),
                                dataset=new_dataset,
                                column_id=column_id_mapping[str(cell.column.id)],
                                row_id=row_id_mapping[cell.row_id],
                                value=cell.value,
                                value_infos=(
                                    cell.value_infos
                                    if cell.value_infos
                                    else json.dumps({})
                                ),
                                status=cell.status,
                                deleted=False,
                            )
                        )

                # Each copied image gets its own object and claim.
                image_claims = import_image_slots.copy_slot_objects(
                    new_cells, new_dataset.organization_id, copied_images
                )
                # Bulk create cells
                Cell.objects.bulk_create(new_cells)
                ImportImageSlotClaim.objects.bulk_create(image_claims)

                # Clear lists for next batch
                new_rows = []
                new_cells = []

            return self._gm.success_response(
                {
                    "message": "Dataset duplicated successfully",
                    "new_dataset_id": str(new_dataset.id),
                    "new_dataset_name": new_dataset.name,
                    "columns_copied": len(column_id_mapping),
                    "rows_copied": source_row_count,
                }
            )

        except Exception as e:
            import_image_slots.remove_copied_objects(copied_images)
            logger.exception(str(e))
            transaction.set_rollback(True)
            logger.exception(f"Error in duplication of dataset: {str(e)}")
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_DUPLICATE_DATASET")
            )


@row_activity_requests
class MergeDatasetView(APIView):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    @validated_request(
        request_serializer=MergeDatasetRequestSerializer,
        responses={200: MergeDatasetResponseSerializer, **MODEL_HUB_ERROR_RESPONSES},
    )
    @transaction.atomic
    def post(self, request, dataset_id, *args, **kwargs):
        copied_images = []
        from model_hub.services.dataset_schema import (
            rejecting_schema,
            user_columns,
            validate_rows,
        )

        try:
            request_data = request.validated_data
            target_dataset_id = request_data.get("target_dataset_id")
            row_ids = request_data.get("row_ids") or []
            selected_all_rows = request_data.get("selected_all_rows", False)
            if not target_dataset_id:
                return self._gm.bad_request(
                    get_error_message("MISSING_SOURCE_DATASET_ID")
                )

            # Lock the dataset, not the nullable workspace join in the scope.
            target_dataset = (
                _request_dataset_queryset(request)
                .select_for_update(of=("self",))
                .filter(id=target_dataset_id)
                .first()
            )
            if not target_dataset:
                return self._gm.not_found("Target dataset not found")
            source_dataset = (
                _request_dataset_queryset(request).filter(id=dataset_id).first()
            )
            if not source_dataset:
                return self._gm.not_found("Source dataset not found")
            if source_dataset.id == target_dataset.id:
                return self._gm.bad_request(
                    "Source and target datasets cannot be the same"
                )

            # Resolve the complete selection before any destination writes.
            if selected_all_rows:
                if row_ids and len(row_ids) > 0:
                    source_rows = Row.objects.exclude(id__in=row_ids).filter(
                        dataset=source_dataset, deleted=False
                    )
                else:
                    source_rows = Row.objects.filter(
                        dataset=source_dataset, deleted=False
                    )
            else:
                source_rows = Row.objects.filter(
                    id__in=row_ids, dataset=source_dataset, deleted=False
                )
            source_rows = list(source_rows.order_by("order", "id"))
            if not selected_all_rows and len(source_rows) != len(row_ids):
                return self._gm.bad_request(get_error_message("ROW_NOT_FOUND"))

            new_rows_count = len(source_rows)
            existing_rows_count = Row.objects.filter(
                dataset=target_dataset, deleted=False
            ).count()
            if (
                new_rows_count > 0
                and log_and_deduct_cost_for_resource_request is not None
            ):
                call_log_row = log_and_deduct_cost_for_resource_request(
                    organization=getattr(request, "organization", None)
                    or request.user.organization,
                    api_call_type=APICallTypeChoices.ROW_ADD.value,
                    config={"total_rows": existing_rows_count + new_rows_count},
                    workspace=request.workspace,
                )
                if (
                    call_log_row is None
                    or call_log_row.status == APICallStatusChoices.RESOURCE_LIMIT.value
                ):
                    transaction.set_rollback(True)
                    return dataset_row_limit_reached_response(ROW_LIMIT_REACHED_MESSAGE)
                call_log_row.status = APICallStatusChoices.SUCCESS.value
                call_log_row.save()

            # Get max order of target dataset to append rows at the end
            last_row = (
                Row.all_objects.filter(dataset=target_dataset)
                .order_by("-order")
                .first()
            )
            if last_row:
                max_order = last_row.order
            else:
                max_order = -1

            # Get columns in the order specified by source_dataset's column_order
            source_column_order = source_dataset.column_order or []
            source_columns = []
            for col_id in source_column_order:
                col = Column.objects.filter(
                    id=col_id, dataset=source_dataset, deleted=False
                ).first()
                if col:
                    source_columns.append(col)

            # Add any columns that might not be in column_order
            remaining_cols = (
                Column.objects.filter(dataset=source_dataset, deleted=False)
                .exclude(id__in=source_column_order)
                .exclude(
                    source__in=[
                        SourceChoices.EXPERIMENT.value,
                        SourceChoices.EXPERIMENT_EVALUATION.value,
                        SourceChoices.EXPERIMENT_EVALUATION_TAGS.value,
                    ]
                )
            )
            source_columns.extend(remaining_cols)

            target_columns = Column.objects.filter(
                dataset=target_dataset, deleted=False
            ).exclude(
                source__in=[
                    SourceChoices.EXPERIMENT.value,
                    SourceChoices.EXPERIMENT_EVALUATION.value,
                    SourceChoices.EXPERIMENT_EVALUATION_TAGS.value,
                ]
            )

            target_columns = list(target_columns)

            column_mapping = {}  # Maps source column IDs to target column IDs
            new_columns = []

            # First, map existing columns while maintaining order
            for source_col in source_columns:
                matching_col = next(
                    (
                        col
                        for col in target_columns
                        if col.name == source_col.name
                        and col.data_type == source_col.data_type
                    ),
                    None,
                )

                if matching_col:
                    column_mapping[str(source_col.id)] = str(matching_col.id)
                else:
                    # Create new column for unmatched source columns
                    new_col_id = uuid.uuid4()
                    new_columns.append(
                        Column(
                            id=new_col_id,
                            name=source_col.name,
                            data_type=source_col.data_type,
                            source=SourceChoices.OTHERS.value,
                            dataset=target_dataset,
                        )
                    )
                    column_mapping[str(source_col.id)] = str(new_col_id)

            # Validate and copy the same cell values, including absent target fields.
            cells_by_row = {row.id: [] for row in source_rows}
            for offset in range(0, len(source_rows), 1000):
                for cell in Cell.objects.filter(
                    row__in=source_rows[offset : offset + 1000],
                    column_id__in=column_mapping,
                    deleted=False,
                ):
                    cells_by_row[cell.row_id].append(cell)
            existing_rows = (
                list(
                    Row.objects.filter(dataset=target_dataset, deleted=False).order_by(
                        "order", "id"
                    )
                )
                if new_columns
                else []
            )
            schema = rejecting_schema(target_dataset)
            if schema is not None:
                schema_columns = user_columns(target_dataset) + new_columns
                types = {column.name: column.data_type for column in schema_columns}
                if len(types) != len(schema_columns):
                    raise serializers.ValidationError(
                        "Schema enforcement requires unique column names."
                    )
                names = {str(column.id): column.name for column in schema_columns}

                def proposed_rows():
                    for row in source_rows:
                        values = dict.fromkeys(types)
                        for cell in cells_by_row[row.id]:
                            name = names.get(column_mapping[str(cell.column_id)])
                            if name is not None:
                                values[name] = cell.value
                        yield values
                    # Backfilled nulls must also satisfy the existing rows' schema.
                    for offset in range(0, len(existing_rows), 1000):
                        batch_rows = existing_rows[offset : offset + 1000]
                        values_by_row = {
                            row.id: dict.fromkeys(types) for row in batch_rows
                        }
                        for cell in Cell.objects.filter(
                            row__in=batch_rows,
                            column_id__in=names,
                            deleted=False,
                        ):
                            name = names[str(cell.column_id)]
                            values_by_row[cell.row_id][name] = cell.value
                        yield from values_by_row.values()

                validate_rows(schema, proposed_rows(), types)

            # Bulk create new columns
            if new_columns:
                Column.objects.bulk_create(new_columns)

                # Update target dataset's column order and config
                column_order = target_dataset.column_order or []
                column_config = target_dataset.column_config or {}

                # Add new columns in the same order as source dataset
                for source_col in source_columns:
                    if str(source_col.id) in column_mapping:
                        new_col_id = column_mapping[str(source_col.id)]
                        # Only add to column_order if it's a new column
                        if new_col_id not in column_order:
                            column_order.append(new_col_id)
                            column_config[new_col_id] = {
                                "is_visible": True,
                                "is_frozen": None,
                            }

                target_dataset.column_order = column_order
                target_dataset.column_config = column_config
                target_dataset.save()

                # Backfill exactly the destination rows checked before publication.
                for offset in range(0, len(existing_rows), 1000):
                    Cell.objects.bulk_create(
                        [
                            Cell(dataset=target_dataset, row=row, column=column)
                            for row in existing_rows[offset : offset + 1000]
                            for column in new_columns
                        ],
                        batch_size=1000,
                    )

            batch_size = 1000
            current_order = max_order + 1

            for i in range(0, len(source_rows), batch_size):
                batch_rows = source_rows[i : i + batch_size]
                new_rows = []
                new_cells = []
                row_id_mapping = {}

                # Create new rows
                for row in batch_rows:
                    new_row_id = uuid.uuid4()
                    row_id_mapping[row.id] = new_row_id
                    new_rows.append(
                        Row(
                            id=new_row_id,
                            dataset=target_dataset,
                            order=current_order,
                        )
                    )
                    current_order += 1

                # Bulk create rows
                Row.objects.bulk_create(new_rows)

                # Get cells for current batch of rows
                batch_cells = (
                    cell for row in batch_rows for cell in cells_by_row[row.id]
                )

                # Create new cells
                for cell in batch_cells:
                    if str(cell.column_id) in column_mapping:
                        new_cells.append(
                            Cell(
                                id=uuid.uuid4(),
                                dataset=target_dataset,
                                column_id=column_mapping[str(cell.column_id)],
                                row_id=row_id_mapping[cell.row_id],
                                value=cell.value,
                                value_infos=(
                                    cell.value_infos
                                    if cell.value_infos
                                    else json.dumps({})
                                ),
                                status=cell.status,
                            )
                        )

                # Incoming rows also need editable destination-only/empty cells.
                occupied = {(cell.row_id, str(cell.column_id)) for cell in new_cells}
                new_cells.extend(
                    Cell(dataset=target_dataset, row=row, column=column)
                    for row in new_rows
                    for column in target_columns + new_columns
                    if (row.id, str(column.id)) not in occupied
                )

                # Each copied image gets its own object and claim.
                image_claims = import_image_slots.copy_slot_objects(
                    new_cells, target_dataset.organization_id, copied_images
                )
                # Bulk create cells
                if new_cells:
                    Cell.objects.bulk_create(new_cells)
                    ImportImageSlotClaim.objects.bulk_create(image_claims)

            return self._gm.success_response(
                {
                    "message": "Datasets merged successfully",
                    "rows_added": len(source_rows),
                    "new_columns_created": len(new_columns),
                    "columns_mapped": len(column_mapping) - len(new_columns),
                }
            )

        except serializers.ValidationError as error:
            import_image_slots.remove_copied_objects(copied_images)
            transaction.set_rollback(True)
            return self._gm.bad_request(error.detail)
        except Exception as e:
            import_image_slots.remove_copied_objects(copied_images)
            transaction.set_rollback(True)
            logger.exception(f"Error in merging the datasets: {str(e)}")
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_MERGE_DATASETS")
            )


class GetDerivedDatasets(APIView):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]
    # parser_classes = (MultiPartParser, FormParser, JSONParser)

    @swagger_auto_schema(
        responses={
            200: DatasetExplanationSummaryResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        }
    )
    def get(self, request, dataset_id, *args, **kwargs):
        try:
            dataset = _request_dataset_queryset(request).filter(id=dataset_id).first()
            if not dataset:
                return self._gm.not_found(get_error_message("DATASET_NOT_FOUND"))

            # Filter datasets and exclude those with null experiments
            # A quick test's hidden host and its variant are in no list.
            derived_datasets = without_quick_tests(
                _request_experiment_dataset_queryset(request).filter(
                    experiment__dataset=dataset
                ),
                prefix="experiment__",
            ).select_related("experiment")

            serializer = DerivedDatasetSerializer(derived_datasets, many=True)
            filtered_data = [
                data for data in serializer.data if data["experiment"] is not None
            ]
            return self._gm.success_response(filtered_data)

        except Exception as e:
            logger.exception(f"Error in fetching the derived dataset: {str(e)}")
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_GET_DERIVED_DATASET")
            )


class GetBaseColumnsView(APIView):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    @swagger_auto_schema(
        responses={200: BaseColumnsResponseSerializer, **MODEL_HUB_ERROR_RESPONSES}
    )
    def get(self, request):
        try:
            dataset_ids = request.query_params.getlist(
                "dataset_ids", []
            ) or request.query_params.getlist("datasetIds", [])

            # Authorize the entire selection, not only the datasets returned by a filter.
            require_comparison_datasets(request, dataset_ids)

            # Get all columns per dataset in a single query
            excluded_sources = [
                SourceChoices.EXPERIMENT.value,
                SourceChoices.EXPERIMENT_EVALUATION_TAGS.value,
                SourceChoices.EVALUATION_TAGS.value,
                SourceChoices.OPTIMISATION_EVALUATION_TAGS.value,
                SourceChoices.EVALUATION.value,
                SourceChoices.EXPERIMENT_EVALUATION.value,
                SourceChoices.OPTIMISATION_EVALUATION.value,
                SourceChoices.EVALUATION_REASON.value,
            ]

            columns = (
                _request_column_queryset(request)
                .filter(dataset_id__in=dataset_ids)
                .exclude(source__in=excluded_sources)
                .values("dataset_id", "name")
            )

            # Group column names by dataset_id
            columns_by_dataset = {dataset_id: set() for dataset_id in dataset_ids}
            for col in columns:
                dataset_id = str(col["dataset_id"])
                columns_by_dataset[dataset_id].add(col["name"])

            # Find intersection of column names across all datasets
            common_columns = (
                set.intersection(*columns_by_dataset.values())
                if columns_by_dataset
                else set()
            )

            return self._gm.success_response({"base_columns": list(common_columns)})

        except Http404:
            raise
        except Exception as e:
            logger.exception(f"Error in fetching base columns: {str(e)}")
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_GET_BASE_COLUMNS")
            )


class GetCompareDatasetRow(APIView):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    @swagger_auto_schema(
        responses={
            200: CompareDatasetRowResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        }
    )
    def get(self, request, compare_id, row_id=None, *args, **kwargs):
        if row_id is None:
            return self._gm.custom_error_response(
                status.HTTP_405_METHOD_NOT_ALLOWED,
                "Use DELETE to remove compare dataset files.",
                code="method_not_allowed",
            )
        if _request_lacks_compare_scope(request):
            return self._gm.not_found(get_error_message("DATASET_NOT_FOUND"))
        try:
            # Every dataset of the stored comparison must be in the request
            # scope before its pages or cells are read.
            stored_metadata = _read_compare_metadata(compare_id)
            if stored_metadata is None or not _comparison_in_request_scope(
                request, stored_metadata
            ):
                return self._gm.not_found(get_error_message("DATASET_NOT_FOUND"))
            stored_datasets = stored_metadata["comparison_datasets"]

            metadata = {"status": "processing", "file_row_ids": {}}
            metadata_path = get_compare_metadata_path(compare_id)

            # Read the marker once up front: a missing marker is an unknown or
            # cleaned-up comparison; a partial write is still processing.
            try:
                with open(metadata_path) as f:
                    metadata = json.load(f)
            except OSError as exc:
                raise Http404("Comparison not found") from exc
            except ValueError:
                metadata = {"status": "processing", "file_row_ids": {}}
            else:
                require_comparison_metadata(request, metadata)

            if (not metadata.get("status") == "completed") and (
                str(row_id) not in (metadata.get("file_row_ids") or {})
            ):
                logger.info(
                    f"Comparison metadata still processing for compare_id: {compare_id} and row_id: {row_id}"  # noqa: G004
                )
                return Response(
                    {
                        "status": True,
                        "result": {
                            "status": "processing",
                            "compare_id": str(compare_id),
                            "row_id": str(row_id),
                        },
                    },
                    status=status.HTTP_202_ACCEPTED,
                    headers={"Retry-After": "2"},
                )

            if metadata.get("comparison_datasets") != stored_datasets:
                return self._gm.not_found(get_error_message("DATASET_NOT_FOUND"))

            response = defaultdict()
            row_found = False

            # Find the page for the current row_id
            page_name = metadata.get("file_row_ids").get(str(row_id))
            if not page_name:
                return self._gm.bad_request("Row ID not found")

            # Extract page index from the page_name (e.g., "page_1" -> 1)
            page_index = int(page_name.split("_")[1])

            # Collect rows for the current page
            rows_in_page = [
                row_id
                for row_id, page in metadata["file_row_ids"].items()
                if page == page_name
            ]

            # Find the position of the current row in the page
            try:
                row_pos = rows_in_page.index(str(row_id))
            except ValueError:
                return self._gm.bad_request("Row not found in current page")

            # Determine previous and next row IDs
            prev_row_id = None
            next_row_id = None

            # Handle previous row navigation
            if row_pos > 0:
                prev_row_id = rows_in_page[row_pos - 1]
            else:
                # If it's the first row in the page, get the last row from the previous page (if any)
                if page_index > 1:
                    prev_page_name = f"page_{page_index - 1}"
                    prev_page_rows = [
                        row_id
                        for row_id, page in metadata["file_row_ids"].items()
                        if page == prev_page_name
                    ]
                    prev_row_id = prev_page_rows[-1] if prev_page_rows else None

            # Handle next row navigation
            if row_pos < len(rows_in_page) - 1:
                next_row_id = rows_in_page[row_pos + 1]
            else:
                # If it's the last row in the page, get the first row from the next page (if any)
                if page_index < int(metadata.get("total_pages")):
                    next_page_name = f"page_{page_index + 1}"
                    next_page_rows = [
                        row_id
                        for row_id, page in metadata["file_row_ids"].items()
                        if page == next_page_name
                    ]
                    next_row_id = next_page_rows[0] if next_page_rows else None

            response["prev_row_id"] = prev_row_id
            response["next_row_id"] = next_row_id

            # Fetch the table data for the current page (page_index)
            data = download_json_from_s3(
                object_key=f"compare/{compare_id}/page_{page_index}.json"
            )

            # Find the specific row data on this page
            row_found = False
            for table_data in data["table"]:
                if str(table_data["row_id"]) == str(row_id):
                    row_found = True
                    response["table"] = [table_data]
                    break

            if not row_found:
                return self._gm.bad_request(get_error_message("ROW_NOT_FOUND"))

            comparison_datasets = metadata.get("comparison_datasets")
            dynamic_sources = [
                SourceChoices.RUN_PROMPT.value,
                SourceChoices.EXPERIMENT_EVALUATION_TAGS.value,
                SourceChoices.EVALUATION_TAGS.value,
                SourceChoices.OPTIMISATION_EVALUATION_TAGS.value,
                SourceChoices.EVALUATION.value,
                SourceChoices.EXPERIMENT_EVALUATION.value,
                SourceChoices.OPTIMISATION_EVALUATION.value,
                SourceChoices.EVALUATION_REASON.value,
            ]
            base_column_name = metadata.get("base_column_name")
            common_columns = metadata.get("common_column_names")
            dataset_info = metadata.get("dataset_info")
            dynamic_columns = list(
                Column.objects.filter(
                    name__in=common_columns,
                    dataset__id__in=comparison_datasets,
                    source__in=dynamic_sources,
                ).select_related("dataset")
            )

            dataset_priority = {ds: i for i, ds in enumerate(comparison_datasets)}

            dynamic_columns = sorted(
                dynamic_columns,
                key=lambda col: (
                    dataset_priority.get(str(col.dataset_id), len(dataset_priority)),
                    col.name,
                ),
            )

            if dynamic_columns:
                eval_metrics_needed = []
                for common_name in common_columns:
                    for ds in comparison_datasets:
                        comp_col = Column.objects.get(
                            dataset=ds, name=common_name, deleted=False
                        )
                        # comp_col = columns_lookup.get((ds.id, common_name))
                        if comp_col and comp_col.source in dynamic_sources[1:]:
                            source_id = comp_col.source_id or ""
                            eval_id = (
                                source_id.split("-sourceid-")[1]
                                if "-sourceid-" in source_id
                                else source_id
                            )
                            if eval_id:
                                eval_metrics_needed.append(eval_id)

                eval_metrics = {}
                if eval_metrics_needed:
                    for metric in UserEvalMetric.objects.filter(
                        id__in=eval_metrics_needed, deleted=False
                    ):
                        eval_metrics[str(metric.id)] = metric.status

                cells = Cell.objects.filter(
                    column__in=dynamic_columns,
                    dataset__in=comparison_datasets,
                    deleted=False,
                    row__deleted=False,
                ).all()
                cell_lookup = {
                    (str(cell.dataset_id), cell.column.name, str(cell.row_id)): cell
                    for cell in cells
                }

                columns_qs = Column.objects.filter(
                    name__in=common_columns, dataset__id__in=comparison_datasets
                )
                base_columns = {}
                for col in columns_qs:
                    if col.name == base_column_name:
                        base_columns[str(col.dataset.id)] = col

                for row_data in response["table"]:
                    base_cell_value = row_data[
                        str(base_columns[metadata.get("base_dataset_id")].id)
                    ]["cell_value"]
                    row_info = dataset_info[base_cell_value]
                    base_values = {}
                    for dyn_col in dynamic_columns:
                        current_cell = cell_lookup.get(
                            (
                                str(dyn_col.dataset.id),
                                dyn_col.name,
                                row_info[str(dyn_col.dataset.id)],
                            )
                        )
                        # current_cell = cells.get(dataset=ds, column__name=dyn_col.name, row_id=row_info[str(ds.id)])
                        if current_cell:
                            value_infos = (
                                json.loads(current_cell.value_infos)
                                if current_cell.value_infos
                                else {}
                            )
                            current_cell_metadata = value_infos.get("metadata") or {}
                            if isinstance(metadata, str):
                                current_cell_metadata = json.loads(
                                    current_cell_metadata
                                )

                            if str(dyn_col.dataset.id) == metadata.get(
                                "base_dataset_id"
                            ):
                                base_values[dyn_col.name] = current_cell.value

                            cell_diff = (
                                get_diff(base_values[dyn_col.name], current_cell.value)
                                if str(dyn_col.dataset.id)
                                != metadata.get("base_dataset_id")
                                and dyn_col.source == dynamic_sources[0]
                                else None
                            )
                            row_data[str(dyn_col.id)] = {
                                "cell_value": current_cell.value,
                                "cell_diff_value": cell_diff,
                                "status": current_cell.status,
                                "value_infos": value_infos,
                                "metadata": current_cell_metadata,
                                "cell_row_id": str(current_cell.row_id),
                            }

            return self._gm.success_response(response)

        except Http404:
            raise
        except Exception as e:
            logger.exception(f"Error in fetching compare dataset row: {str(e)}")
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_COMPARE_DATASETS")
            )

    @swagger_auto_schema(
        responses={
            200: CompareDatasetDeleteResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        }
    )
    def delete(self, request, compare_id, row_id=None, *args, **kwargs):
        if row_id is not None:
            return self._gm.custom_error_response(
                status.HTTP_405_METHOD_NOT_ALLOWED,
                "Use DELETE /datasets/delete-compare/{compare_id}/ to remove compare dataset files.",
                code="method_not_allowed",
            )
        if _request_lacks_compare_scope(request):
            return self._gm.not_found(get_error_message("DATASET_NOT_FOUND"))
        try:
            try:
                with open(get_compare_metadata_path(compare_id)) as metadata_file:
                    metadata = json.load(metadata_file)
            except (OSError, ValueError) as exc:
                raise Http404("Comparison not found") from exc
            require_comparison_metadata(request, metadata)
            # Clean up only after authorizing the cache. The marker is in this
            # process's compare root, which a worker cannot see in the
            # distributed install, so clean up here.
            start_compare_cleanup(compare_id)
            return self._gm.success_response(
                {"message": "File(s) deleted successfully"}
            )
        except Http404:
            raise
        except Exception as e:
            logger.exception(f"Error in deleting compare dataset file: {str(e)}")
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_DELETE_COMPARE_DATASET_FILE")
            )


class CompareDatasetsView(APIView):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    def refuse_before_acl(self, request):
        """Checked by the dataset route guard before its ACL reads anything,
        so a request that can name no dataset is not found rather than
        refused for a dataset's permission."""

        if _comparison_out_of_scope(request):
            return self._gm.not_found(get_error_message("DATASET_NOT_FOUND"))
        return None

    def read_metadata_safely(self, file_path, max_retries=5, retry_delay=0.1):
        """
        Read a JSON file with retry logic to handle concurrent write operations.
        """
        retries = 0
        while retries < max_retries:
            try:
                with open(file_path) as f:
                    return json.load(f)
            except (json.JSONDecodeError, ValueError):
                # If reading fails, wait briefly and try again
                retries += 1
                if retries >= max_retries:
                    # Return a safe default if all retries fail
                    return {
                        "status": "processing",
                        "total_processed": 0,
                        "total_pages": 0,
                    }
                time.sleep(retry_delay)

    def generate_dataset_info(self, comparison_datasets, base_columns):
        try:
            close_old_connections()
            column_map = {ds.id: base_columns[ds.id].id for ds in comparison_datasets}
            column_ids = list(column_map.values())

            # Single query to fetch all relevant cells
            all_cells = Cell.objects.filter(
                column__in=column_ids, deleted=False, row__deleted=False
            ).values_list("column_id", "value", "row_id")

            # Create a mapping of dataset_id -> {value -> row_id}
            dataset_value_map = defaultdict(dict)
            # Also track which datasets have each value
            value_to_datasets = defaultdict(set)

            column_to_dataset = {col_id: ds_id for ds_id, col_id in column_map.items()}

            for column_id, value, row_id in all_cells:
                ds_id = column_to_dataset[column_id]
                dataset_value_map[ds_id][value] = row_id
                value_to_datasets[value].add(ds_id)

            # Only keep values present in all datasets
            num_datasets = len(comparison_datasets)
            common_values = {
                val
                for val, datasets in value_to_datasets.items()
                if len(datasets) == num_datasets
            }

            # Build final dataset_info
            dataset_info = {}
            for value in common_values:
                dataset_info[value] = {}
                for ds_id in dataset_value_map:
                    if value in dataset_value_map[ds_id]:
                        dataset_info[value][str(ds_id)] = str(
                            dataset_value_map[ds_id][value]
                        )

            return dataset_info
        finally:
            close_old_connections()

    def process_other_datasets(
        self,
        base_val,
        col_name,
        og_cell,
        columns_lookup,
        data_by_dataset,
        ds,
        dynamic_sources,
        i,
    ):
        try:
            close_old_connections()
            ds_id = str(ds.id)
            if ds_id in data_by_dataset and base_val in data_by_dataset[ds_id]:
                cells_dict = data_by_dataset[ds_id][base_val]
                cell = cells_dict.get(col_name)
                if cell:
                    col_obj = columns_lookup.get(
                        (ds.id, col_name)
                    ) or Column.objects.get(dataset=ds, name=col_name)
                    if col_obj.source in dynamic_sources:
                        return None
                    value_infos = (
                        json.loads(cell.value_infos) if cell.value_infos else {}
                    )
                    metadata = {}
                    if isinstance(value_infos, dict):
                        metadata = value_infos.get("metadata") or {}
                        if isinstance(metadata, str):
                            metadata = json.loads(metadata)
                    diff_value = None
                    cell_value = cell.value
                    included_sources = [
                        SourceChoices.EXTRACTED_JSON.value,
                        SourceChoices.CLASSIFICATION.value,
                        SourceChoices.EXTRACTED_ENTITIES.value,
                        SourceChoices.API_CALL.value,
                        SourceChoices.PYTHON_CODE.value,
                        SourceChoices.VECTOR_DB.value,
                        SourceChoices.CONDITIONAL.value,
                        SourceChoices.OTHERS.value,
                        SourceChoices.RUN_PROMPT.value,
                    ]
                    if (
                        not (i == 0 or "-reason" in col_name)
                        and (col_obj.source in included_sources)
                        and (
                            col_obj.data_type
                            not in [
                                DataTypeChoices.AUDIO.value,
                                DataTypeChoices.IMAGE.value,
                            ]
                        )
                    ):
                        diff_value = get_diff(og_cell.value, cell.value)
                    return {
                        "col_id": str(col_obj.id),
                        "cell_value": cell_value,
                        "cell_diff_value": diff_value,
                        "status": cell.status,
                        "value_infos": value_infos,
                        "metadata": metadata,
                        "cell_row_id": str(cell.row_id),
                    }
            return None
        finally:
            close_old_connections()

    def process_base_values(
        self, ds, common_base_values, dataset_info, base_column_name, columns_qs
    ):
        try:
            close_old_connections()
            tstart = time.time()
            averages = defaultdict(dict)
            ds_id = str(ds.id)
            # Collect all row IDs for this dataset from dataset_info
            row_ids = [
                dataset_info[base_val][ds_id]
                for base_val in common_base_values
                if ds_id in dataset_info[base_val]
            ]
            if not row_ids:
                return {}, {}

            # col_names = [base_column_name] + list(common_columns)
            columns = columns_qs.filter(dataset=ds).prefetch_related("cell_set")
            cells = Cell.objects.filter(
                row__id__in=row_ids, column__in=columns, deleted=False
            ).select_related("column", "row")

            logger.info(
                f"Time Taken to fetch columns, cells in process_base_values: {time.time() - tstart}"
            )

            # Get column names for each column_id for faster lookup
            column_id_to_name = {col.id: col.name for col in columns}
            base_column_id = None
            for col in columns:
                if col.name == base_column_name:
                    base_column_id = col.id
                    break

            cells_list = list(cells)

            def process_cell_batch(batch, column_id_to_name, base_column_id):
                local_row_to_cells = defaultdict(dict)
                local_row_to_base_val = {}

                for cell in batch:
                    row_id = cell.row_id
                    column_id = cell.column_id
                    value = cell.value
                    column_name = column_id_to_name.get(column_id)

                    local_row_to_cells[row_id][column_name] = cell

                    # Check if this is the base column
                    if column_id == base_column_id:
                        local_row_to_base_val[row_id] = value

                return local_row_to_cells, local_row_to_base_val

            batch_size = max(1, len(cells_list) // 5)

            batches = [
                cells_list[i : i + batch_size]
                for i in range(0, len(cells_list), batch_size)
            ]
            # Group cells by row_id and column
            row_to_cells = defaultdict(dict)
            row_to_base_val = {}

            with ThreadPoolExecutor(max_workers=5) as executor:
                process_func = partial(
                    process_cell_batch,
                    column_id_to_name=column_id_to_name,
                    base_column_id=base_column_id,
                )

                # Submit all batches for processing
                future_results = [
                    executor.submit(process_func, batch) for batch in batches
                ]

                # Collect results as they complete
                for future in as_completed(future_results):
                    try:
                        local_row_to_cells, local_row_to_base_val = future.result()

                        # Merge results from this batch into main dictionaries
                        for row_id, col_names in local_row_to_cells.items():
                            row_to_cells[row_id].update(col_names)

                        row_to_base_val.update(local_row_to_base_val)

                    except Exception as e:
                        logger.error(f"Error processing batch: {str(e)}")

            logger.info(
                f"Time Taken to process cells in process_base_values: {time.time() - tstart}"
            )

            for column in columns:
                avg_result = calculate_column_average(column, row_ids=row_ids)
                averages[(ds_id, column.name)] = avg_result.get("average")

            logger.info(
                f"Time Taken to fetch process columns in process_base_values: {time.time() - tstart}"
            )

            # Map base values to row data
            base_val_to_row = {}
            for _row_id, cells_dict in row_to_cells.items():
                if base_column_name in cells_dict:
                    base_val = cells_dict[base_column_name].value
                    if base_val in common_base_values:
                        base_val_to_row[base_val] = cells_dict

            logger.info(
                f"Time Taken to create base_val_to_row in process_base_values: {time.time() - tstart}"
            )

            # data_by_dataset[ds_id] = base_val_to_row
            return {ds_id: base_val_to_row}, averages
        finally:
            connection.close()
            close_old_connections()

    def prepare_compare_dataset(
        self,
        dataset_id,
        common_base_values,
        base_column_name,
        data_by_dataset,
        comparison_datasets,
        columns_lookup,
        main_base_column,
        common_columns,
        compare_id,
        column_config,
        dataset_info,
        dynamic_sources,
    ):
        try:
            close_old_connections()
            # Build table rows using pre-fetched data
            table = []
            main_ds_id = str(dataset_id)
            metadata_path = get_compare_metadata_path(compare_id)
            os.makedirs(get_compare_local_dir(compare_id), exist_ok=True)
            with open(metadata_path, "w") as f:
                json.dump(
                    {
                        "status": "processing",
                        "total_rows": len(common_base_values),
                        "total_pages": (len(common_base_values) + 9) // 10,
                        "total_processed": 0,
                        "dataset_info": dataset_info,
                        "base_column_name": base_column_name,
                        "base_dataset_id": main_ds_id,
                        "comparison_datasets": [
                            str(comparison_dataset.id)
                            for comparison_dataset in comparison_datasets
                        ],
                        "common_column_names": list(
                            common_columns.union({base_column_name})
                        ),
                    },
                    f,
                    indent=4,
                )
                f.truncate()

            last_index_processed = None
            rowid_in_file = {}
            for index, base_val in enumerate(common_base_values):
                row_data = {"row_id": str(uuid.uuid4())}
                if (
                    main_ds_id in data_by_dataset
                    and base_val in data_by_dataset[main_ds_id]
                ):
                    main_cells = data_by_dataset[main_ds_id][base_val]
                    main_cell = main_cells.get(base_column_name)
                    if main_cell:
                        value_infos = (
                            json.loads(main_cell.value_infos)
                            if main_cell.value_infos
                            else {}
                        )
                        metadata = value_infos.get("metadata") or {}
                        if isinstance(metadata, str):
                            metadata = json.loads(metadata)
                        row_data[str(main_base_column.id)] = {
                            "cell_value": main_cell.value,
                            "status": main_cell.status,
                            "value_infos": value_infos,
                            "metadata": metadata,
                            "cell_row_id": str(main_cell.row_id),
                        }

                for col_name in common_columns:
                    main_cells = data_by_dataset[main_ds_id][base_val]
                    og_cell = main_cells.get(col_name)

                    with ThreadPoolExecutor(max_workers=10) as executor:
                        futures = []
                        for i, ds in enumerate(comparison_datasets):
                            future = executor.submit(
                                self.process_other_datasets,
                                base_val,
                                col_name,
                                og_cell,
                                columns_lookup,
                                data_by_dataset,
                                ds,
                                dynamic_sources,
                                i,
                            )
                            futures.append(future)

                        for future in as_completed(futures):
                            try:
                                result = future.result()
                                if result is not None:
                                    row_data[result.pop("col_id")] = result
                            except Exception as e:
                                logger.exception(
                                    f"Error in processing other datasets: {str(e)}"
                                )

                table.append(row_data)
                if index % 10 == 0 and index != 0:
                    compare_json = {
                        "column_config": column_config,
                        "table": table[index - 10 : index],
                    }

                    logger.info(f"Writing page {index // 10} to file")
                    rowid_in_file.update(
                        {
                            str(table["row_id"]): f"page_{index // 10}"
                            for table in compare_json["table"]
                        }
                    )
                    upload_compare_json_to_s3(
                        compare_id=compare_id,
                        compare_json=compare_json,
                        page_name=f"page_{index // 10}.json",
                    )

                    with open(metadata_path, "r+") as f:
                        metadata = json.load(f)
                        metadata["total_processed"] = index // 10
                        metadata["file_row_ids"] = rowid_in_file
                        f.seek(0)
                        json.dump(metadata, f, indent=4)
                        f.truncate()  # Important to prevent potential file corruption if new data is shorter

                    last_index_processed = index

            lo = last_index_processed if last_index_processed is not None else 0
            leftover_compare_json = {
                "column_config": column_config,
                "table": table[lo:],
            }
            rowid_in_file.update(
                {
                    str(table["row_id"]): f"page_{index // 10 + 1}"
                    for table in leftover_compare_json["table"]
                }
            )

            if leftover_compare_json:
                upload_compare_json_to_s3(
                    compare_id=compare_id,
                    compare_json=leftover_compare_json,
                    page_name=f"page_{(index // 10) + 1}.json",
                )

            with open(metadata_path, "r+") as f:
                metadata = json.load(f)
                metadata["status"] = "completed"
                metadata["total_processed"] = len(common_base_values) // 10
                metadata["file_row_ids"] = rowid_in_file
                f.seek(0)
                json.dump(metadata, f, indent=4)
                f.truncate()  # Important to prevent potential file corruption if new data is shorter

        except Exception as e:
            logger.exception(f"Error in preparing compare dataset: {str(e)}")
        finally:
            close_old_connections()

    def get_paginated_compare_json(
        self,
        compare_id,
        start,
        end,
        start_page,
        end_page,
        common_columns,
        comparison_datasets,
        columns_lookup,
        dataset_id,
        columns_qs,
        common_base_values,
        dataset_info,
        base_column_name,
        dynamic_sources,
        result,
        *,
        total_pages,
    ):
        time_start = time.time()
        result.setdefault("table", [])
        # The comparison has pages 1 to total_pages; a page after them is empty.
        page_range = range(start_page, min(end_page, int(total_pages) + 1))
        if not page_range:
            return result

        # Dictionary to store future results keyed by page number
        results_by_page: dict[Any, Any] = {}
        args_list = [
            (compare_id, page, start, end, start_page, end_page) for page in page_range
        ]
        max_workers = min(5, len(page_range))

        def fetch_page(args):
            compare_id, page, start, end, start_page, end_page = args
            object_key = f"compare/{compare_id}/page_{page}.json"
            json_data = download_json_from_s3(object_key)

            start_idx = start % 10 if page == start_page else 0
            end_idx = (
                (end % 10 if end % 10 != 0 else 10) if page == end_page - 1 else 10
            )
            sliced_table = json_data.get("table", [])[start_idx:end_idx]

            return page, sliced_table, json_data.get("column_config")

        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            futures = {executor.submit(fetch_page, args): args[1] for args in args_list}

            for future in as_completed(futures):
                page, table_slice, column_config = future.result()
                results_by_page[page] = (table_slice, column_config)

        # Re-assemble results in page order
        for page in sorted(results_by_page.keys()):
            table_slice, column_config = results_by_page[page]
            result["table"].extend(table_slice)
            if "column_config" not in result and column_config:
                result["column_config"] = column_config

        logger.info(
            f"Time taken for extracting paginated data: {time.time() - time_start}"
        )

        dynamic_columns = list(
            Column.objects.filter(
                name__in=common_columns,
                dataset__in=comparison_datasets,
                source__in=dynamic_sources,
            ).select_related("dataset")
        )

        dataset_priority = {ds.id: i for i, ds in enumerate(comparison_datasets)}

        dynamic_columns = sorted(
            dynamic_columns,
            key=lambda col: (
                dataset_priority.get(col.dataset_id, len(dataset_priority)),
                col.name,
            ),
        )
        if dynamic_columns:
            base_ds = comparison_datasets[0]
            base_columns = {}
            for col in columns_qs:
                if col.name == base_column_name:
                    base_columns[str(col.dataset_id)] = col
            col_conf = result["column_config"]

            eval_metrics_needed = []
            for common_name in common_columns:
                for ds in comparison_datasets:
                    comp_col = columns_lookup.get((ds.id, common_name))
                    if comp_col and comp_col.source in dynamic_sources[1:]:
                        source_id = comp_col.source_id or ""
                        eval_id = (
                            source_id.split("-sourceid-")[1]
                            if "-sourceid-" in source_id
                            else source_id
                        )
                        if eval_id:
                            eval_metrics_needed.append(eval_id)

            eval_metrics = {}
            if eval_metrics_needed:
                for metric in UserEvalMetric.objects.filter(
                    id__in=eval_metrics_needed, deleted=False
                ):
                    eval_metrics[str(metric.id)] = metric.status

            averages = {}
            max_workers = min(5, len(comparison_datasets))
            with ThreadPoolExecutor(max_workers=max_workers) as executor:
                futures = []

                for ds in comparison_datasets:
                    future = executor.submit(
                        self.process_base_values,
                        ds,
                        common_base_values,
                        dataset_info,
                        base_column_name,
                        columns_qs,
                    )
                    futures.append(future)

                for future in as_completed(futures):
                    check, avg_result = future.result()
                    if check is not None:
                        averages.update(avg_result)

            cells = Cell.objects.filter(
                column__in=dynamic_columns,
                dataset__in=comparison_datasets,
                deleted=False,
                row__deleted=False,
            ).all()
            cell_lookup = {
                (cell.dataset_id, cell.column.name, str(cell.row_id)): cell
                for cell in cells
            }
            for dyn in dynamic_columns:
                status = dyn.status
                if (
                    dyn.source == dynamic_sources[0]
                    and RunPrompter.objects.filter(
                        id=dyn.source_id, deleted=False
                    ).exists()
                ):
                    status = RunPrompter.objects.get(id=dyn.source_id).status
                else:
                    eval_id = (
                        dyn.source_id.split("-sourceid-")[1]
                        if dyn.source_id and "-sourceid-" in dyn.source_id
                        else dyn.source_id
                    )
                    if eval_id and eval_id in eval_metrics:
                        status = eval_metrics[eval_id]
                main_common_col = columns_lookup.get((dataset_id, dyn.name))
                if not main_common_col:
                    main_common_col = columns_qs.get(
                        dataset_id=dataset_id, name=dyn.name
                    )
                avg_score = averages.get((str(dyn.dataset.id), dyn.name), None)
                col_conf.append(
                    {
                        "id": str(dyn.id),
                        "name": dyn.dataset.name,
                        "data_type": dyn.data_type,
                        "origin_type": dyn.source,
                        "dataset_id": str(dyn.dataset.id),
                        "status": status,
                        "source_id": dyn.source_id,
                        "group": {
                            "id": str(main_common_col.id),
                            "name": main_common_col.name,
                            "data_type": main_common_col.data_type,
                            "origin": (
                                "Evaluation"
                                if main_common_col.source in dynamic_sources[1:]
                                else "Dataset"
                            ),
                        },
                        "average_score": avg_score,
                    }
                )
                base_values = {}
                for row_data in result["table"]:
                    base_cell_value = row_data[
                        str(base_columns[str(comparison_datasets[0].id)].id)
                    ]["cell_value"]
                    row_info = dataset_info[base_cell_value]
                    og_cell = cell_lookup.get(
                        (base_ds.id, dyn.name, row_info.get(str(base_ds.id)))
                    )
                    if og_cell:
                        base_values[row_info.get(str(base_ds.id))] = og_cell.value

                    current_cell = cell_lookup.get(
                        (dyn.dataset.id, dyn.name, row_info.get(str(dyn.dataset.id)))
                    )

                    if current_cell:
                        # Process the cell value and metadata
                        value_infos = {}
                        if current_cell.value_infos:
                            try:
                                value_infos = json.loads(current_cell.value_infos)
                            except (json.JSONDecodeError, TypeError):
                                value_infos = {}

                        current_cell_metadata = value_infos.get("metadata", {})
                        if isinstance(current_cell_metadata, str):
                            try:
                                current_cell_metadata = json.loads(
                                    current_cell_metadata
                                )
                            except (json.JSONDecodeError, TypeError):
                                current_cell_metadata = {}

                        # Calculate cell_diff only for non-base datasets and only for certain columns
                        cell_diff = None
                        if (
                            dyn.dataset != base_ds
                            and dyn.source == dynamic_sources[0]
                            and row_info.get(str(base_ds.id)) in base_values
                        ):
                            cell_diff = get_diff(
                                base_values[row_info.get(str(base_ds.id))],
                                current_cell.value,
                            )

                        # Set the cell data
                        row_data[str(dyn.id)] = {
                            "cell_value": current_cell.value,
                            "cell_diff_value": cell_diff,
                            "status": current_cell.status,
                            "value_infos": value_infos,
                            "metadata": current_cell_metadata,
                            "cell_row_id": str(current_cell.row_id),
                        }

            result["column_config"] = col_conf

        return result

    @validated_request(
        request_serializer=CompareDatasetSerializer,
        responses={200: CompareDatasetResponseSerializer, **MODEL_HUB_ERROR_RESPONSES},
    )
    def post(self, request, dataset_id, *args, **kwargs):
        if _comparison_out_of_scope(request):
            return self._gm.not_found(get_error_message("DATASET_NOT_FOUND"))
        try:
            start_time = time.time()
            # Authorize all request and row-map parents before reading or creating cache files.
            validated_data = request.validated_data
            requested_ids = [str(dataset_id), *map(str, validated_data["dataset_ids"])]
            datasets_in_scope = _comparison_dataset_queryset(request)
            require_comparison_datasets(request, requested_ids, datasets_in_scope)
            require_comparison_rows(requested_ids, validated_data["dataset_info"])
            page_size = validated_data["page_size"]
            current_page = validated_data["current_page_index"]
            base_column_name = validated_data["base_column_name"]
            requested_compare_id = (
                str(validated_data["compare_id"])
                if validated_data.get("compare_id")
                else None
            )

            # Stored pages are served only for the selection they were built
            # for. Any other compare_id, or one with no stored comparison on
            # this server, is built again under a new compare_id.
            compare_id = str(uuid.uuid4())
            cached_metadata = None
            if requested_compare_id:
                requested_metadata_path = get_compare_metadata_path(
                    requested_compare_id
                )
                if os.path.exists(requested_metadata_path):
                    stored_metadata = self.read_metadata_safely(requested_metadata_path)
                    if _cached_comparison_matches_selection(
                        stored_metadata,
                        dataset_id,
                        validated_data["dataset_ids"],
                        base_column_name,
                    ):
                        compare_id = requested_compare_id
                        cached_metadata = stored_metadata
            start = current_page * page_size
            end = start + page_size

            compare_dir = get_compare_local_dir(compare_id)
            metadata_path = get_compare_metadata_path(compare_id)
            os.makedirs(compare_dir, exist_ok=True)
            # Only this process can see the marker, so it also expires it.
            start_local_sweeper()

            dynamic_sources = [
                SourceChoices.RUN_PROMPT.value,
                SourceChoices.EXPERIMENT_EVALUATION_TAGS.value,
                SourceChoices.EVALUATION_TAGS.value,
                SourceChoices.OPTIMISATION_EVALUATION_TAGS.value,
                SourceChoices.EVALUATION.value,
                SourceChoices.EXPERIMENT_EVALUATION.value,
                SourceChoices.OPTIMISATION_EVALUATION.value,
                SourceChoices.EVALUATION_REASON.value,
            ]

            # Physical pages covering the half-open requested row interval.
            start_page = start // 10 + 1
            end_page = (end + 9) // 10 + 1

            if cached_metadata is not None:
                metadata = cached_metadata
                # Serve stored pages only for datasets and rows this request
                # may read.
                cached_ids = require_comparison_metadata(
                    request, metadata, datasets_in_scope
                )
                if set(map(str, cached_ids)) != set(requested_ids):
                    raise Http404("Comparison not found")
                dataset_ids = [str(did) for did in validated_data["dataset_ids"]]
                if not dataset_ids:
                    return self._gm.bad_request("No dataset IDs provided.")
                ordered_ids = [str(dataset_id)] + [str(did) for did in dataset_ids]
                if len(set(ordered_ids)) != len(ordered_ids):
                    return self._gm.bad_request("Invalid dataset IDs provided.")

                # Create the Case/When expressions for ordering
                preserved_order = Case(
                    *[When(id=id, then=pos) for pos, id in enumerate(ordered_ids)],
                    output_field=IntegerField(),
                )

                datasets = datasets_in_scope.filter(id__in=ordered_ids).order_by(
                    preserved_order
                )
                if len(datasets) != len(dataset_ids) + 1:
                    return self._gm.not_found(get_error_message("DATASET_NOT_FOUND"))

                comparison_datasets = list(datasets)

                # While processing, progress is the last uploaded one-based page.
                # Wait for the whole requested range, but not nonexistent pages.
                last_required_page = min(
                    end_page - 1, int(metadata.get("total_pages", 0))
                )
                loop_start = time.time()
                while metadata.get("status") not in (
                    "completed",
                    "failed",
                ) and int(metadata.get("total_processed") or 0) < min(
                    end_page - 1, int(metadata.get("total_pages") or 0)
                ):
                    logger.info("waiting for files to be created")
                    metadata = self.read_metadata_safely(metadata_path)
                    if time.time() - loop_start > 300:
                        return self._gm.bad_request(
                            get_error_message("FAILED_TO_COMPARE_DATASETS")
                        )
                    time.sleep(0.1)
                result = {}
                result["metadata"] = {
                    "compare_id": compare_id,
                    "total_rows": int(metadata.get("total_rows")),
                    "total_pages": (int(metadata.get("total_rows")) + page_size - 1)
                    // page_size,
                }
                columns_qs = (
                    Column.objects.filter(
                        dataset__in=comparison_datasets, deleted=False
                    )
                    .select_related("dataset")
                    .prefetch_related("cell_set")
                    .all()
                )

                averages = {}
                max_workers = min(5, len(comparison_datasets))
                dataset_info = metadata.get("dataset_info")
                common_base_values = list(dataset_info.keys())
                columns_qs = (
                    Column.objects.filter(
                        dataset__in=comparison_datasets, deleted=False
                    )
                    .select_related("dataset")
                    .prefetch_related("cell_set")
                    .all()
                )
                with ThreadPoolExecutor(max_workers=max_workers) as executor:
                    futures = []

                    for ds in comparison_datasets:
                        future = executor.submit(
                            self.process_base_values,
                            ds,
                            common_base_values,
                            dataset_info,
                            base_column_name,
                            columns_qs,
                        )
                        futures.append(future)

                    for future in as_completed(futures):
                        check, avg_result = future.result()
                        if check is not None:
                            averages.update(avg_result)

                columns_by_dataset = {
                    dataset.id: set() for dataset in comparison_datasets
                }
                columns_lookup = {}
                base_columns = {}
                for col in columns_qs:
                    if col.name == base_column_name:
                        base_columns[str(col.dataset_id)] = col
                    else:
                        columns_by_dataset[col.dataset_id].add(col.name)
                        columns_lookup[(col.dataset_id, col.name)] = col

                common_columns = (
                    set.intersection(*columns_by_dataset.values())
                    if columns_by_dataset
                    else set()
                )

                result = self.get_paginated_compare_json(
                    compare_id,
                    start,
                    end,
                    start_page,
                    end_page,
                    common_columns,
                    comparison_datasets,
                    columns_lookup,
                    dataset_id,
                    columns_qs,
                    common_base_values,
                    dataset_info,
                    base_column_name,
                    dynamic_sources,
                    result,
                    total_pages=metadata.get("total_pages", 0),
                )

                return self._gm.success_response(result)

            # Check if dataset_info and common_column_names are provided
            dataset_info = validated_data["dataset_info"]
            common_column_names = validated_data["common_column_names"]

            if dataset_info and common_column_names:
                # Use provided data
                dataset_ids = list(
                    {
                        ds_id
                        for base_val_dict in dataset_info.values()
                        for ds_id in base_val_dict.keys()
                    }
                )
                if str(dataset_id) not in dataset_ids:
                    dataset_ids.insert(0, str(dataset_id))

                common_columns = set(common_column_names)
            else:
                dataset_ids = [str(did) for did in validated_data["dataset_ids"]]
                if not dataset_ids:
                    return self._gm.bad_request("No dataset IDs provided.")

            # list dataset ids in order main_datset id then other dataset ids
            ordered_ids = [str(dataset_id)] + [str(did) for did in dataset_ids]
            if len(set(ordered_ids)) != len(ordered_ids):
                return self._gm.bad_request("Invalid dataset IDs provided.")

            # Create the Case/When expressions for ordering
            preserved_order = Case(
                *[When(id=id, then=pos) for pos, id in enumerate(ordered_ids)],
                output_field=IntegerField(),
            )

            # Apply the filter and ordering
            datasets = datasets_in_scope.filter(id__in=ordered_ids).order_by(
                preserved_order
            )
            if len(datasets) != len(dataset_ids) + 1:
                return self._gm.not_found(get_error_message("DATASET_NOT_FOUND"))
            for dst in datasets:
                logger.info(f"Datasets: {dst.id}  {dst.name}")

            comparison_datasets = list(datasets)
            columns_qs = (
                Column.objects.filter(dataset__in=comparison_datasets, deleted=False)
                .select_related("dataset")
                .prefetch_related("cell_set")
                .all()
            )

            columns_by_dataset = {dataset.id: set() for dataset in comparison_datasets}
            columns_lookup = {}
            base_columns = {}
            for col in columns_qs:
                if col.name == base_column_name:
                    base_columns[col.dataset_id] = col
                else:
                    columns_by_dataset[col.dataset_id].add(col.name)
                    columns_lookup[(col.dataset_id, col.name)] = col

            common_columns = (
                set.intersection(*columns_by_dataset.values())
                if columns_by_dataset
                else set()
            )

            if len(base_columns) != len(comparison_datasets):
                return self._gm.bad_request(
                    f"Base column {base_column_name} not present in provided datasets"
                )

            logger.info(
                f"Time taken to fetch base columns: {time.time() - start_time} seconds"
            )
            # If dataset_info not provided, find common base values and corresponding row IDs
            if not dataset_info:
                dataset_info = self.generate_dataset_info(
                    comparison_datasets, base_columns
                )

            logger.info(
                f"Time taken to fetch dataset info: {time.time() - start_time} seconds"
            )

            common_base_values = set(dataset_info.keys())

            # Pre-fetch all relevant cells in bulk for each dataset
            data_by_dataset: dict[Any, Any] = {}
            averages = {}
            max_workers = min(5, len(comparison_datasets))
            with ThreadPoolExecutor(max_workers=max_workers) as executor:
                futures = []

                for ds in comparison_datasets:
                    future = executor.submit(
                        self.process_base_values,
                        ds,
                        common_base_values,
                        dataset_info,
                        base_column_name,
                        columns_qs,
                    )
                    futures.append(future)

                for future in as_completed(futures):
                    result, avg_result = future.result()
                    if result is not None:
                        data_by_dataset.update(result)
                        averages.update(avg_result)

            logger.info(
                f"Time taken to get averages: {time.time() - start_time} seconds"
            )

            # Build column configuration using precomputed averages
            column_config = []
            main_base_column = base_columns[dataset_id]
            base_avg_score = averages.get((str(dataset_id), base_column_name), None)
            column_config.append(
                {
                    "id": str(main_base_column.id),
                    "name": main_base_column.name,
                    "data_type": main_base_column.data_type,
                    "origin_type": main_base_column.source,
                    "dataset_id": str(dataset_id),
                    "status": main_base_column.status,
                    "source_id": main_base_column.source_id,
                    "group": {
                        "id": str(main_base_column.id),
                        "name": main_base_column.name,
                        "data_type": main_base_column.data_type,
                        "origin": "Dataset",
                    },
                    "average_score": base_avg_score,
                }
            )

            # Build common column configurations
            # logger.info(f"eval_metrics {eval_metrics}")
            for common_name in common_columns:
                # Get the main column for this common name just once
                main_common_col = columns_lookup.get((dataset_id, common_name))
                if not main_common_col:
                    main_common_col = columns_qs.get(
                        dataset_id=dataset_id, name=common_name
                    )

                for ds in comparison_datasets:
                    ds_id = str(ds.id)
                    comp_col = columns_lookup.get((ds.id, common_name))
                    if not comp_col:
                        comp_col = columns_qs.get(dataset=ds, name=common_name)

                    avg_score = averages.get((ds_id, common_name), None)

                    if comp_col.source in dynamic_sources:
                        continue

                    column_config.append(
                        {
                            "id": str(comp_col.id),
                            "name": ds.name,
                            "data_type": comp_col.data_type,
                            "origin_type": comp_col.source,
                            "dataset_id": str(ds.id),
                            "status": comp_col.status,
                            "source_id": comp_col.source_id,
                            "group": {
                                "id": str(main_common_col.id),
                                "name": main_common_col.name,
                                "data_type": main_common_col.data_type,
                                "origin": "Dataset",
                            },
                            "average_score": avg_score,
                        }
                    )

            logger.info(
                f"Time taken to prepare column config: {time.time() - start_time} seconds"
            )
            compare_json = {}

            if len(common_base_values) > 0:
                # Use ThreadPoolExecutor directly for complex objects that can't be serialized
                import concurrent.futures

                with concurrent.futures.ThreadPoolExecutor(max_workers=1) as executor:
                    executor.submit(
                        _prepare_compare_dataset_impl,
                        dataset_id,
                        common_base_values,
                        base_column_name,
                        data_by_dataset,
                        comparison_datasets,
                        columns_lookup,
                        main_base_column,
                        common_columns,
                        compare_id,
                        column_config,
                        dataset_info,
                        dynamic_sources,
                    )

                loop_start = time.time()
                while not os.path.exists(metadata_path):
                    logger.info("waiting for metadata file to be created")
                    if time.time() - loop_start > 300:
                        return self._gm.bad_request(
                            get_error_message("FAILED_TO_COMPARE_DATASETS")
                        )
                    time.sleep(0.1)
                metadata = self.read_metadata_safely(metadata_path)

                loop_start = time.time()
                while (not metadata.get("status") == "completed") and (
                    not metadata.get("total_processed") >= end_page - 1
                ):
                    if time.time() - loop_start > 300:
                        return self._gm.bad_request(
                            get_error_message("FAILED_TO_COMPARE_DATASETS")
                        )
                    metadata = self.read_metadata_safely(metadata_path)
                    logger.info("waiting for metadata file to be updated")
                    time.sleep(0.1)

                logger.info(
                    f"Time taken to get actual data: {time.time() - start_time} seconds"
                )

                compare_json = self.get_paginated_compare_json(
                    compare_id,
                    start,
                    end,
                    start_page,
                    end_page,
                    common_columns,
                    comparison_datasets,
                    columns_lookup,
                    dataset_id,
                    columns_qs,
                    common_base_values,
                    dataset_info,
                    base_column_name,
                    dynamic_sources,
                    compare_json,
                    total_pages=metadata.get("total_pages", 0),
                )
            else:
                compare_json = {"column_config": column_config, "table": []}

            compare_json.update(
                {
                    "metadata": {
                        "compare_id": compare_id,
                        "total_rows": (
                            int(metadata.get("total_rows", 0))
                            if "metadata" in locals()
                            else 0
                        ),
                        "total_pages": (
                            (int(metadata.get("total_rows", 0)) + page_size - 1)
                            // page_size
                            if "metadata" in locals()
                            else 0
                        ),
                    }
                }
            )

            return self._gm.success_response(compare_json)

        except Http404:
            raise
        except Exception as e:
            logger.exception(f"Error in comparing the datasets: {str(e)}")
            # return self._gm.bad_request(get_error_message('FAILED_TO_COMPARE_DATASETS'))
            return self._gm.bad_request(str(e))


class DownloadComparisonDatasetView(APIView):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    def refuse_before_acl(self, request):
        """Checked by the dataset route guard before its ACL reads anything,
        so a request that can name no dataset is not found rather than
        refused for a dataset's permission."""

        if _comparison_out_of_scope(request):
            return self._gm.not_found(get_error_message("DATASET_NOT_FOUND"))
        return None

    @validated_request(
        request_serializer=CompareDatasetSerializer,
        responses={
            200: openapi.Response(
                "CSV export",
                schema=openapi.Schema(type=openapi.TYPE_FILE),
            ),
            **MODEL_HUB_ERROR_RESPONSES,
        },
    )
    def post(self, request, dataset_id, *args, **kwargs):
        if _comparison_out_of_scope(request):
            return self._gm.not_found(get_error_message("DATASET_NOT_FOUND"))
        try:
            # Resolve every dataset in the request scope before reading data,
            # each once: the datasets the route guard resolved and checked
            # are used as they are.
            checked = getattr(self, "dataset_acl_checked", None)
            datasets_in_scope = (
                _comparison_dataset_queryset(request) if checked is None else None
            )

            def resolve(ds_id):
                if datasets_in_scope is not None:
                    return datasets_in_scope.filter(id=ds_id).first()
                try:
                    return checked.get(uuid.UUID(str(ds_id)))
                except (TypeError, ValueError, AttributeError):
                    return None

            if resolve(dataset_id) is None:
                return self._gm.not_found(get_error_message("DATASET_NOT_FOUND"))
            validated_data = request.validated_data
            compare_id = (
                str(validated_data["compare_id"])
                if validated_data.get("compare_id")
                else None
            )
            base_column_name = validated_data["base_column_name"]
            dataset_ids = [str(did) for did in validated_data["dataset_ids"]]
            dataset_info = validated_data.get("dataset_info", {})
            common_column_names = validated_data.get("common_column_names", [])
            rows_from_request = True

            if not base_column_name:
                return self._gm.bad_request(
                    get_error_message("FAILED_TO_GET_BASE_COLUMNS")
                )

            # Ensure main dataset is included in comparison
            dataset_ids = list(dict.fromkeys(dataset_ids))
            if str(dataset_id) not in dataset_ids:
                dataset_ids.insert(0, str(dataset_id))
            comparison_datasets = []
            for ds_id in dataset_ids:
                dataset = resolve(ds_id)
                if dataset is None:
                    return self._gm.not_found(get_error_message("DATASET_NOT_FOUND"))
                comparison_datasets.append(dataset)

            # Stored rows are used only for the selection they were built for.
            # Any other compare_id is handled like one with no stored
            # comparison: the rows sent with the request are used.
            if compare_id:
                metadata_path = get_compare_metadata_path(compare_id)
                if os.path.exists(metadata_path):
                    with open(metadata_path) as f:
                        metadata = json.load(f)
                    if _cached_comparison_matches_selection(
                        metadata,
                        dataset_id,
                        [ds_id for ds_id in dataset_ids if ds_id != str(dataset_id)],
                        base_column_name,
                    ):
                        loop_start = time.time()
                        while metadata.get("status") != "completed":
                            if time.time() - loop_start > 300:
                                return self._gm.bad_request(
                                    get_error_message("FAILED_TO_DOWNLOAD_DATASET")
                                )
                            time.sleep(0.2)
                            with open(metadata_path) as f:
                                metadata = json.load(f)
                        dataset_info = metadata.get("dataset_info")
                        common_column_names = metadata.get("common_column_names")
                        rows_from_request = False

            if not dataset_info or not common_column_names:
                return self._gm.bad_request(
                    get_error_message("FAILED_TO_DOWNLOAD_DATASET")
                )

            common_base_values = []
            # if not dataset_info:
            #     return self._gm.bad_request(get_error_message("NO_DATASET_INFO_PROVIDED"))

            common_base_values = list(dataset_info.keys())

            # if not common_base_values:
            #     return self._gm.bad_request("No common base values found.")

            # Prepare the data for CSV
            data = defaultdict(list)

            # For each common base value
            for base_val in common_base_values:
                row_data = {base_column_name: base_val}

                # For each dataset, fetch the cells for this base value
                for ds in comparison_datasets:
                    ds_id = str(ds.id)

                    # Get row_id from dataset_info if available
                    row_id = None
                    if base_val in dataset_info and ds_id in dataset_info[base_val]:
                        row_id = dataset_info[base_val][ds_id]

                    # A row must belong to this authorized dataset. A row sent
                    # for the requested dataset that is not found in it returns
                    # 404; a row sent for a compared dataset that is not found
                    # in it is left out of the export.
                    if row_id:
                        row = Row.no_workspace_objects.filter(
                            dataset=ds, id=row_id, deleted=False
                        ).first()
                        if row is None:
                            if rows_from_request and ds_id == str(dataset_id):
                                return self._gm.not_found("Row not found")
                            continue
                        cells = Cell.objects.filter(
                            dataset=ds,
                            row=row,
                            column__dataset=ds,
                            column__name__in=common_column_names,
                            column__deleted=False,
                            deleted=False,
                        ).select_related("column")

                        for cell in cells:
                            col_name = cell.column.name + "-" + ds.name
                            row_data[col_name] = cell.value

                # Add this row to our data
                for col in row_data:
                    val = row_data.get(col, "")
                    data[col].append(sanitize_csv_cell(val if val is not None else ""))

            # Convert to pandas DataFrame
            df = pd.DataFrame(data)
            df.columns = [sanitize_csv_cell(str(c)) for c in df.columns]

            # Create CSV in-memory
            buffer = io.BytesIO()
            df.to_csv(buffer, index=False, encoding="utf-8")
            buffer.seek(0)

            # Create the response with the file
            filename = f"dataset_comparison_{dataset_id}.csv"
            response = FileResponse(
                buffer, as_attachment=True, filename=filename, content_type="text/csv"
            )
            return response

        except Exception as e:
            logger.exception(f"Error in downloading the dataset: {str(e)}")
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_DOWNLOAD_DATASET")
            )


class CompareDatasetsStatsView(APIView):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    @validated_request(
        request_serializer=CompareDatasetStatsRequestSerializer,
        responses={
            200: CompareDatasetStatsResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
    )
    def post(self, request, dataset_id, *args, **kwargs):
        if _request_lacks_compare_scope(request):
            return self._gm.not_found(get_error_message("DATASET_NOT_FOUND"))
        try:
            # Extract parameters from the request
            request_data = request.validated_data
            base_column_name = request_data.get("base_column_name")
            dataset_ids = [str(did) for did in request_data.get("dataset_ids", [])]
            stat_type = request_data.get("stat_type", "evaluation")

            if str(dataset_id) not in dataset_ids:
                dataset_ids.insert(0, str(dataset_id))
            if _request_dataset_queryset(request).filter(
                id__in=dataset_ids
            ).count() != len(set(dataset_ids)):
                return self._gm.not_found("Dataset not found")

            require_comparison_datasets(request, dataset_ids)
            base_columns = (
                _request_column_queryset(request)
                .filter(dataset__in=dataset_ids, name=base_column_name, deleted=False)
                .values_list("id", flat=True)
            )

            if not base_columns or len(base_columns) == 0:
                return self._gm.bad_request(
                    f"Base column {base_column_name} not found in any of the datasets"
                )

            if len(base_columns) != len(dataset_ids):
                return self._gm.bad_request(
                    f"Base column {base_column_name} not found in all datasets"
                )

            cells_qs = Cell.objects.filter(
                dataset_id__in=dataset_ids,
                column_id__in=base_columns,
                status=CellStatus.PASS.value,
                deleted=False,
            ).select_related("dataset", "column")

            # Group cells by dataset_id
            cells_by_value: dict[Any, Any] = {}
            row_ids_by_value: dict[Any, Any] = {}
            row_ids = []
            for cell in cells_qs:
                if str(cell.value) not in cells_by_value:
                    cells_by_value[str(cell.value)] = []
                    row_ids_by_value[str(cell.value)] = set()
                cells_by_value[str(cell.value)].append(cell)
                row_ids_by_value[str(cell.value)].add(str(cell.row_id))

            for _value, cells in cells_by_value.items():
                length_of_datasets = len(dataset_ids)
                length_of_cells = len(cells)

            if length_of_cells % length_of_datasets == 0:
                row_ids_set = row_ids_by_value[str(cell.value)]
                row_ids.extend(list(row_ids_set))

            match stat_type:
                case "evaluation":
                    template_ids = UserEvalMetric.objects.filter(
                        dataset_id__in=dataset_ids,
                        deleted=False,
                        template__deleted=False,
                    ).values_list("template_id", flat=True)
                    templates = EvalTemplate.no_workspace_objects.filter(
                        id__in=template_ids, deleted=False
                    )

                    response = {}
                    for dataset_id in dataset_ids:
                        final_data = []

                        with ThreadPoolExecutor(max_workers=10) as executor:
                            results = list(
                                executor.map(
                                    lambda template, dataset_id=dataset_id: (
                                        get_eval_stats(
                                            template,
                                            dataset_id,
                                            None,
                                            row_ids,  # noqa: B023
                                        )
                                    ),
                                    templates,
                                )
                            )
                            final_data.extend(results)

                        response[dataset_id] = final_data

                    return self._gm.success_response(response)

                case "run_prompt":
                    run_prompters = RunPrompter.objects.filter(
                        dataset_id__in=dataset_ids, deleted=False
                    )

                    response = {}
                    for id in dataset_ids:
                        final_data = get_prompt_stats(run_prompters, id, row_ids)
                        response[id] = final_data

                    return self._gm.success_response(response)

                case _:
                    return self._gm.bad_request(get_error_message("INVALID_STAT_TYPE"))

        except Http404:
            raise
        except Exception as e:
            logger.exception(f"Error in comparing the datasets stats: {str(e)}")
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_COMPARE_DATASETS_STATS")
            )


class AddCompareExperimentEvalView(APIView):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    @validated_request(
        request_serializer=CompareExperimentEvalRequestSerializer,
        responses={
            200: DevelopDatasetMessageResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
    )
    def post(self, request, dataset_id, *args, **kwargs):
        if _request_lacks_compare_scope(request):
            return self._gm.not_found(get_error_message("DATASET_NOT_FOUND"))
        organization = (
            getattr(request, "organization", None) or request.user.organization
        )

        request_data = request.validated_data
        require_comparison_datasets(
            request, [dataset_id, *request_data.get("dataset_ids", [])]
        )
        get_object_or_404(
            _request_eval_template_queryset(request),
            id=request_data["template_id"],
        )
        serializer = UserEvalSerializer(data=request_data)
        run = request_data.get("run", False)
        save_as_template = request_data.get("save_as_template", False)
        if serializer.is_valid():
            validated_data = serializer.validated_data
            dataset_ids = [str(did) for did in request_data.get("dataset_ids", [])]

            if str(dataset_id) not in dataset_ids:
                dataset_ids.append(str(dataset_id))
            if _request_dataset_queryset(request).filter(
                id__in=dataset_ids
            ).count() != len(set(dataset_ids)):
                return self._gm.not_found("Dataset not found")

            template_id = validated_data.get("template_id")
            source_template = (
                _request_eval_template_queryset(request).filter(id=template_id).first()
                if is_uuid(str(template_id))
                else None
            )
            if source_template is None:
                return self._gm.not_found("Eval template not found")
            (validated_data.get("config", {}).get("mapping", {}).get("input"))
            # for dataset_id in dataset_ids:
            #     for key in validated_data.get("config", {}).get("mapping", {}).keys():
            #         validated_data["config"]["mapping"][key] = str(Column.objects.filter(dataset_id=dataset_id, name=validated_data.get("config", {}).get("mapping", {}).get(key), deleted=False).id)

            if UserEvalMetric.objects.filter(
                name=validated_data.get("name"),
                organization=organization,
                dataset_id__in=dataset_ids,
                deleted=False,
            ).exists():
                return self._gm.bad_request(get_error_message("EVAL_NAME_EXISTS"))

            if save_as_template:
                if (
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

                template = source_template
                new_template = EvalTemplate(
                    name=validated_data.get("name"),
                    description=template.description,
                    config=template.config,
                    eval_tags=template.eval_tags,
                    organization=getattr(request, "organization", None)
                    or request.user.organization,
                    owner=OwnerChoices.USER.value,
                    criteria=template.criteria,
                    choices=template.choices,
                    multi_choice=template.multi_choice,
                    output_type_normalized=template.output_type_normalized,
                    choice_scores=template.choice_scores,
                    pass_threshold=template.pass_threshold,
                )
                new_config = template.config
                try:
                    runtime_config = normalize_eval_runtime_config(
                        template.config, validated_data.get("config", {})
                    )
                except ValueError as e:
                    return self._gm.bad_request(str(e))
                input_config = runtime_config.get("config", {})
                input_params = runtime_config.get("params", {})
                for key in input_config:
                    if key in new_config.get("config", {}):
                        new_config["config"][key]["default"] = input_config[key]
                if has_function_params_schema(new_config):
                    for key, value in input_params.items():
                        if key in new_config.get("function_params_schema", {}):
                            new_config["function_params_schema"][key]["default"] = value

                new_template.config = new_config
                new_template.save()
                template_id = new_template.id
                selected_template = new_template

            if selected_template is None:
                selected_template = _scoped_eval_template(request, template_id)
            if selected_template is None:
                return self._gm.not_found("Eval template not found")
            # Create a deep copy of the config to avoid modifying the original across iterations
            selected_template = (
                EvalTemplate.no_workspace_objects.get(id=template_id)
                if save_as_template
                else source_template
            )
            try:
                normalized_config = normalize_eval_runtime_config(
                    selected_template.config, validated_data.get("config", {})
                )
                from model_hub.utils.scoring import validate_choice_score_override

                validate_choice_score_override(selected_template, normalized_config)
            except ValueError as e:
                return self._gm.bad_request(str(e))
            from model_hub.utils.eval_validators import (
                get_required_mapping_keys_for_template,
                validate_required_key_mapping,
            )

            missing_keys = validate_required_key_mapping(
                normalized_config.get("mapping", {}),
                get_required_mapping_keys_for_template(selected_template),
            )
            if missing_keys:
                return self._gm.bad_request(
                    f"Missing required mapping keys: {', '.join(missing_keys)}"
                )
            if "reason_column" not in normalized_config:
                normalized_config["reason_column"] = True
            original_config = copy.deepcopy(normalized_config)

            # Helper to extract base column name and JSON path from column_name.path format
            def extract_column_name_and_path(column_name):
                if not column_name or "." not in column_name:
                    return column_name, None
                dot_index = column_name.find(".")
                return column_name[:dot_index], column_name[dot_index + 1 :]

            for dataset_id in set(dataset_ids):
                config = copy.deepcopy(original_config)

                for key in config.get("mapping", {}).keys():
                    column_name = config["mapping"][key]
                    # Handle JSON paths (e.g., "Input.prompt" -> "column_id.prompt")
                    base_column_name, json_path = extract_column_name_and_path(
                        column_name
                    )
                    column_obj = Column.objects.filter(
                        dataset_id=dataset_id,
                        name=base_column_name,
                        deleted=False,
                    ).first()
                    if column_obj:
                        # Append JSON path to column ID if present
                        config["mapping"][key] = (
                            f"{column_obj.id}.{json_path}"
                            if json_path
                            else str(column_obj.id)
                        )
                    else:
                        return self._gm.bad_request(
                            get_error_message("COLUMN_NOT_FOUND") + column_name
                        )

                user_eval_metric = UserEvalMetric.objects.create(
                    name=validated_data.get("name"),
                    organization=organization,
                    dataset_id=dataset_id,
                    template_id=template_id,
                    config=config,
                    status=(
                        StatusType.NOT_STARTED.value
                        if run
                        else StatusType.INACTIVE.value
                    ),
                    user=request.user,
                    model=validated_data.get("model", ModelChoices.TURING_LARGE.value),
                    composite_weight_overrides=validated_data.get(
                        "composite_weight_overrides"
                    ),
                )

                if run:
                    with transaction.atomic():
                        # Use no_workspace_objects manager to avoid the outer join issue with select_for_update
                        dataset = Dataset.no_workspace_objects.select_for_update().get(
                            id=dataset_id
                        )
                        data_type = infer_eval_result_column_data_type(
                            user_eval_metric.template
                        )

                        column = Column.objects.create(
                            name=validated_data.get("name"),
                            data_type=data_type,
                            source=SourceChoices.EVALUATION.value,
                            dataset=dataset,
                            source_id=user_eval_metric.id,
                        )
                        column_order = dataset.column_order
                        column_order.append(str(column.id))
                        dataset.column_order = column_order
                        dataset.save()

                        if validated_data.get("config").get("reason_column"):
                            reason_column, created = Column.objects.get_or_create(
                                name=f"{user_eval_metric.name}-reason",
                                data_type=DataTypeChoices.TEXT.value,
                                source=SourceChoices.EVALUATION_REASON.value,
                                dataset=dataset,
                                source_id=f"{column.id}-sourceid-{user_eval_metric.id}",
                            )
                            column_order.append(str(reason_column.id))
                            dataset.column_order = column_order
                            dataset.save()

            return self._gm.success_response("success")
        return self._gm.bad_request(parse_serialized_errors(serializer))


class CompareDatasetsStartEvalsProcess(APIView):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    @validated_request(
        request_serializer=CompareStartEvalsRequestSerializer,
        responses={
            200: DevelopDatasetMessageResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
    )
    def post(self, request, dataset_id, *args, **kwargs):
        try:
            request_data = request.validated_data
            user_eval_names = request_data.get("user_eval_names", [])
            dataset_ids = [str(did) for did in request_data.get("dataset_ids", [])]

            if not user_eval_names:
                return self._gm.bad_request(get_error_message("MISSSING_EVAL_IDS"))

            if str(dataset_id) not in dataset_ids:
                dataset_ids.append(str(dataset_id))
            if _request_dataset_queryset(request).filter(
                id__in=dataset_ids
            ).count() != len(set(dataset_ids)):
                return self._gm.not_found("Dataset not found")

            require_comparison_datasets(request, dataset_ids)
            # Fetch all UserEvalMetrics in one query
            user_eval_metrics = (
                _request_user_eval_metric_queryset(request)
                .filter(
                    name__in=user_eval_names,
                    dataset_id__in=dataset_ids,
                    organization=getattr(request, "organization", None)
                    or request.user.organization,
                    deleted=False,
                    template__deleted=False,
                )
                .select_related("dataset")
            )

            # Validate metrics existence
            if user_eval_metrics.count() % len(dataset_ids) != 0:
                return self._gm.bad_request(get_error_message("EVALS_NOT_FOUND"))

            # Check for deleted columns
            for metric in user_eval_metrics:
                if metric.column_deleted:
                    return self._gm.bad_request(
                        f"{get_error_message('COLUMN_DELETED')} {metric.name}"
                    )

            # Extract user eval IDs and unique dataset IDs
            user_eval_ids = [metric.id for metric in user_eval_metrics]
            {metric.dataset_id for metric in user_eval_metrics}

            from model_hub.services.external_metrics import external_execution_refusal

            refusal = external_execution_refusal(user_eval_ids)
            if refusal:
                return self._gm.bad_request(refusal)

            # Bulk update UserEvalMetric status
            updated_count = UserEvalMetric.objects.filter(id__in=user_eval_ids).update(
                status=StatusType.NOT_STARTED.value
            )

            if updated_count != len(user_eval_ids):
                return self._gm.bad_request(get_error_message("EVALS_NOT_FOUND"))

            # Bulk update Cell status for evaluation columns
            # Cell.objects.filter(
            #     dataset_id__in=unique_dataset_ids,
            #     column__source_id__in=user_eval_ids,
            #     deleted=False
            # ).update(status=CellStatus.RUNNING.value)

            # Process each metric for column creation
            for metric in user_eval_metrics:
                data_type = infer_eval_result_column_data_type(metric.template)

                # Get or create evaluation column
                column, created = Column.objects.get_or_create(
                    source_id=metric.id,
                    defaults={
                        "name": f"{metric.name}",
                        "data_type": data_type,
                        "source": SourceChoices.EVALUATION.value,
                        "dataset": metric.dataset,
                    },
                )

                if created:
                    # Update dataset column order
                    metric.dataset.column_order.append(str(column.id))
                    metric.dataset.save()

                    # Create reason column
                    reason_column = Column.objects.create(
                        name=f"{metric.name}-reason",
                        data_type=DataTypeChoices.TEXT.value,
                        source=SourceChoices.EVALUATION_REASON.value,
                        dataset=metric.dataset,
                        source_id=f"{column.id}-sourceid-{metric.id}",
                    )
                    metric.dataset.column_order.append(str(reason_column.id))
                    metric.dataset.save()

                # Update Cell status for reason column
                Cell.objects.filter(
                    column__source_id=f"{column.id}-sourceid-{metric.id}", deleted=False
                ).update(status=CellStatus.RUNNING.value)

            return self._gm.success_response(
                f"Successfully updated {updated_count} eval(s) status"
            )

        except Http404:
            raise
        except Exception as e:
            logger.exception(f"Error in starting evaluation process: {str(e)}")
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_START_EVAL_PROCESS")
            )


class GetCompareEvalsListView(APIView):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    @validated_request(
        request_serializer=CompareEvalsListRequestSerializer,
        responses={200: CompareEvalListResponseSerializer, **MODEL_HUB_ERROR_RESPONSES},
    )
    def post(self, request, *args, **kwargs):
        try:
            request_data = request.validated_data
            search_text = request_data.get("search_text", "").strip()
            eval_type = request_data.get("eval_type")
            dataset_ids = [str(did) for did in request_data.get("dataset_ids", [])]
            if not eval_type or eval_type != "user":
                return self._gm.bad_request(
                    get_error_message("INVALID_OR_MISSING_EVAL_TYPE")
                )

            if eval_type == "user":
                if not dataset_ids:
                    return self._gm.bad_request(get_error_message("MISSING_DATASET_ID"))
                return self._get_user_evals(
                    request, dataset_ids, search_text=search_text
                )

        except Http404:
            raise
        except Exception as e:
            logger.exception(f"Error in fetching the eval lists: {str(e)}")
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_GET_EVAL_LISTS")
            )

    def _get_user_evals(self, request, dataset_ids, search_text):
        require_comparison_datasets(request, dataset_ids)
        # Fetch all relevant UserEvalMetrics in one query with preloaded templates
        user_evals = (
            _request_user_eval_metric_queryset(request)
            .filter(
                dataset_id__in=dataset_ids,
                show_in_sidebar=True,
                organization=getattr(request, "organization", None)
                or request.user.organization,
                deleted=False,
                template__deleted=False,
                template__in=_request_eval_template_queryset(request),
                dataset__in=_request_dataset_queryset(request),
            )
            .select_related("template")
        )

        if search_text:
            from model_hub.utils.eval_list import normalize_search_for_name

            user_evals = user_evals.filter(normalize_search_for_name(search_text))

        # Count occurrences of eval names across datasets
        eval_name_count = defaultdict(int)
        for eval in user_evals:
            eval_name_count[eval.name] += 1

        # Identify eval names present in all datasets
        common_eval_names = {
            name for name, count in eval_name_count.items() if count == len(dataset_ids)
        }

        # Filter evaluations to only those with common names (in memory)
        user_evals_list = [
            eval for eval in user_evals if eval.name in common_eval_names
        ]

        # Fetch all relevant columns in one query
        column_ids = Column.objects.filter(
            source_id__in=[str(eval.id) for eval in user_evals_list], deleted=False
        ).values_list("source_id", "id")
        column_map = dict(column_ids)

        # Build response with unique eval names
        run_evals = []
        seen_names = set()
        for eval in user_evals_list:
            if eval.name not in seen_names:
                seen_names.add(eval.name)
                template = eval.template
                run_evals.append(
                    {
                        "id": eval.id,
                        "name": eval.name,
                        "template_name": template.name,
                        "eval_template_name": template.name,
                        "eval_required_keys": template.config.get("required_keys", []),
                        "eval_template_tags": template.eval_tags,
                        "description": template.description,
                        "model": eval.config.get("config", {}).get("model", ""),
                        "column_id": column_map.get(str(eval.id), None),
                        "last_updated": eval.updated_at,
                        "mapping": eval.config.get("mapping", {}),
                        "params": run_settings(eval.config.get("params", {})),
                    }
                )

        return self._gm.success_response({"evals": run_evals})


class ComparePreviewRunEvalView(APIView):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    @validated_request(
        request_serializer=ComparePreviewRunEvalRequestSerializer,
        responses={200: EvalPreviewResponseSerializer, **MODEL_HUB_ERROR_RESPONSES},
    )
    def post(self, request, *args, **kwargs):
        if _request_lacks_compare_scope(request):
            return self._gm.not_found(get_error_message("DATASET_NOT_FOUND"))
        try:
            request_data = request.validated_data
            config = request_data.get("config")
            model = request_data.get("model", ModelChoices.TURING_LARGE.value)
            template_id = str(request_data.get("template_id"))
            dataset_ids = [str(did) for did in request_data.get("dataset_ids", [])]
            dataset_info = request_data.get("dataset_info", {})
            require_comparison_datasets(request, dataset_ids)
            require_comparison_rows(dataset_ids, dataset_info)

            protect = False
            is_only_eval = True

            # Get eval template and setup
            eval_template = (
                _request_eval_template_queryset(request).filter(id=template_id).first()
            )
            if eval_template is None:
                return self._gm.not_found("Eval template not found")
            if _request_dataset_queryset(request).filter(
                id__in=dataset_ids
            ).count() != len(set(dataset_ids)):
                return self._gm.not_found("Dataset not found")
            eval_class = globals().get(eval_template.config.get("eval_type_id"))
            responses = []

            # Create a deep copy of the config
            original_config = copy.deepcopy(config)

            # Evaluation runner setup
            self.futureagi_eval = (
                True
                if eval_template.config.get("eval_type_id") in FUTUREAGI_EVAL_TYPES
                else False
            )
            eval_id = eval_template.config.get("eval_type_id")
            runner = EvaluationRunner(
                eval_id,
                is_only_eval=is_only_eval,
                format_output=True,
                futureagi_eval=self.futureagi_eval,
                # The server sets the recorded usage source; the request's
                # "source" field is accepted but not used.
                source=DATASET_EVALUATION_SOURCE,
                source_id=template_id,
                protect=protect,
            )
            from model_hub.models.evals_metric import EvalTemplateVersion

            runner._resolved_version = EvalTemplateVersion.no_workspace_objects.filter(
                eval_template=eval_template, is_default=True, deleted=False
            ).first()
            runner.eval_template = eval_template
            data_config = config.get("config")
            run_prompt_column = eval_template.config.get("run_prompt_column", False)

            # Convert dataset_ids to a set for faster lookups
            dataset_ids_set = set(dataset_ids)

            row_ids = []
            if dataset_info:
                first_base_value = next(iter(dataset_info.keys()), None)
                if first_base_value:
                    for ds_id in dataset_ids_set:
                        if ds_id in dataset_info[first_base_value]:
                            row_ids.append(dataset_info[first_base_value][ds_id])

            rows = _request_row_queryset(request).filter(
                id__in=row_ids,
                dataset_id__in=dataset_ids,
            )

            # Fetch source from the first dataset if available
            source = (
                Dataset.objects.get(id=dataset_ids[0]).source
                if dataset_ids and rows
                else None
            )

            # Fetch all relevant columns in one query
            all_columns = _request_column_queryset(request).filter(
                dataset_id__in=dataset_ids,
            )
            column_map = {
                (str(col.dataset_id), col.name): str(col.id) for col in all_columns
            }

            # Group rows by dataset
            rows_by_dataset = defaultdict(list)
            for row in rows:
                rows_by_dataset[str(row.dataset.id)].append(row)

            # Process each dataset's rows
            futures = []

            # Helper to extract base column name and JSON path from column_name.path format
            def extract_column_name_and_path(column_name):
                if not column_name or "." not in column_name:
                    return column_name, None
                # Split on first dot to get base column name and JSON path
                dot_index = column_name.find(".")
                return column_name[:dot_index], column_name[dot_index + 1 :]

            # First validate all mappings before starting any threads
            for ds_id, _ds_rows in rows_by_dataset.items():
                dataset_config = copy.deepcopy(original_config)
                mapping = dataset_config.get("mapping", {})
                for key in mapping.keys():
                    column_name = mapping[key]
                    # Extract base column name for JSON paths (e.g., "Input.prompt" -> "Input")
                    base_column_name, _ = extract_column_name_and_path(column_name)
                    if (ds_id, base_column_name) not in column_map:
                        return self._gm.bad_request(
                            get_error_message("COLUMN_NOT_FOUND") + column_name
                        )

            # Wrap function with OTel context propagation for thread safety
            wrapped_process_eval = wrap_for_thread(process_eval_for_single_row)

            from model_hub.utils.feedback_run_scope import (
                STARTED_BY_PERSON,
                feedback_workspace_for_run,
            )

            # Feedback follows the workspace the person started the comparison
            # in; a dataset with no workspace only from the default workspace.
            started_in = getattr(request, "workspace", None) or get_current_workspace()
            started_in_id = getattr(started_in, "id", None)

            with ThreadPoolExecutor(max_workers=10) as executor:
                for ds_id, ds_rows in rows_by_dataset.items():
                    # Each admitted dataset owns its execution scope. In particular,
                    # a NULL-workspace dataset must not borrow the first one's scope.
                    dataset = ds_rows[0].dataset
                    runner = EvaluationRunner(
                        user_eval_metric_id=None,
                        standalone_eval_type_id=eval_id,
                        is_only_eval=is_only_eval,
                        format_output=True,
                        futureagi_eval=self.futureagi_eval,
                        source=request_data.get("source", "dataset_evaluation"),
                        source_id=template_id,
                        protect=protect,
                        organization_id=dataset.organization_id,
                        workspace_id=dataset.workspace_id,
                        feedback_workspace_id=feedback_workspace_for_run(
                            dataset.organization_id,
                            dataset.workspace_id,
                            started_by=STARTED_BY_PERSON,
                            workspace_id=started_in_id,
                        ),
                    )
                    dataset_config = copy.deepcopy(original_config)
                    mapping = dataset_config.get("mapping", {})
                    for key in mapping.keys():
                        column_name = mapping[key]
                        # Handle JSON paths (e.g., "Input.prompt" -> "column_id.prompt")
                        base_column_name, json_path = extract_column_name_and_path(
                            column_name
                        )
                        column_id = column_map[(ds_id, base_column_name)]
                        # Append JSON path to column ID if present
                        mapping[key] = (
                            f"{column_id}.{json_path}" if json_path else column_id
                        )

                    # Process each row in the dataset in parallel
                    for row in ds_rows:
                        future = executor.submit(
                            wrapped_process_eval,
                            runner,
                            request.user,
                            row,
                            mapping,
                            data_config,
                            run_prompt_column,
                            eval_class,
                            eval_template,
                            self.futureagi_eval,
                            source,
                            ds_id,
                            model,
                        )
                        futures.append(future)

                # Collect results from all threads
                for future in futures:
                    response = future.result()
                    responses.append(response)

            return self._gm.success_response({"responses": responses})

        except Http404:
            raise
        except Exception as e:
            logger.exception(f"Error in preview the evaluation: {str(e)}")
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_PREVIEW_EVAL")
            )


class CreateKnowledgeBaseView(APIView):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]
    parser_classes = [MultiPartParser, JSONParser]

    # Check total size of the KB
    def calculate_total_size(self, files, kb_id=None):
        kb = None
        if kb_id:
            kb = KnowledgeBaseFile.objects.filter(id=kb_id).first()
        size = kb.size if kb is not None else 0
        return size + sum(f.size for f in files)  # 1 GB

    def validate_all_files(self, files):
        """
        Validate ALL files using ThreadPoolExecutor (same pattern as original dev).

        Returns only after all validations complete. Does NOT create any DB records.
        KB should only be created if this returns valid=True.

        Args:
            files: List of uploaded file objects

        Returns:
            dict with valid (bool) and files_with_issues (list)
        """
        from concurrent.futures import ThreadPoolExecutor, as_completed

        files_with_issues = []
        max_workers = max(1, min(len(files), 10))
        futures = {}

        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            for file_obj in files:
                futures[executor.submit(self.is_file_readable, file_obj)] = file_obj

            for future in as_completed(futures):
                file_obj = futures[future]
                file_name = file_obj.name

                try:
                    check = future.result()
                except Exception as e:
                    files_with_issues.append(
                        {"name": file_name, "error": f"Unexpected error: {str(e)}"}
                    )
                    continue

                if not check.get("status"):
                    files_with_issues.append(
                        {
                            "name": str(file_name),
                            "error": check.get(
                                "error", f"Unable to upload {file_name}"
                            ),
                        }
                    )

        return {
            "valid": len(files_with_issues) == 0,
            "files_with_issues": files_with_issues,
        }

    def create_files_and_upload(self, files, user, kb_id, org_id=None):
        from concurrent.futures import ThreadPoolExecutor

        files = list(files)
        created_files = []
        file_metadata = {}
        uploads = []

        # A request-owned pool cannot be inherited in a broken state when an
        # application server forks or respawns a worker.
        with ThreadPoolExecutor(
            max_workers=min(10, max(1, len(files))),
            thread_name_prefix="kb-s3-upload",
        ) as executor:
            for file_obj in files:
                file_name = file_obj.name
                file_size = file_obj.size
                extension = file_name.split(".")[-1].lower() if "." in file_name else ""

                file_instance = Files.objects.create(
                    name=file_name,
                    status=StatusType.PROCESSING.value,
                    metadata=json.dumps({"size": file_size}),
                    updated_by=user,
                )

                file_obj.seek(0)
                uploads.append(
                    executor.submit(
                        self._upload_file_to_s3_background,
                        file_obj.read(),
                        file_name,
                        str(kb_id),
                        str(file_instance.id),
                        org_id,
                    )
                )

                file_metadata[str(file_instance.id)] = {
                    "name": file_name,
                    "extension": extension,
                }
                created_files.append(str(file_instance.id))

            # Ingestion is scheduled as soon as this method returns. Every
            # object must exist in storage before that hand-off.
            for file_id, upload in zip(created_files, uploads, strict=True):
                try:
                    uploaded_url = upload.result()
                except Exception as exc:
                    Files.objects.filter(id=file_id).update(
                        status=StatusType.FAILED.value,
                        metadata=json.dumps({"error": str(exc)}),
                    )
                    raise
                Files.objects.filter(id=file_id).update(uploaded_url=uploaded_url)

        return {
            "files": created_files,
            "file_metadata": file_metadata,
        }

    def _upload_file_to_s3_background(
        self, file_bytes, file_name, kb_id, file_id, org_id=None
    ):
        from tfc.utils.storage import upload_file_to_s3

        uploaded_url = upload_file_to_s3(
            file_bytes=file_bytes,
            file_name=file_name,
            kb_id=kb_id,
            file_id=file_id,
            org_id=org_id,
        )
        logger.info(f"Background S3 upload completed for file {file_id}")
        return uploaded_url

    # Check if file is valid
    def is_file_readable(self, file_obj):
        from docx import Document  # lazy
        from pypdf import PdfReader  # lazy
        from pypdf.errors import PdfReadError  # lazy

        try:
            file_name = file_obj.name
            extension = file_name.split(".")[-1].lower()

            try:
                file_obj.seek(0)
                file_bytes = file_obj.read()
                file_stream = io.BytesIO(file_bytes)
                file_stream.seek(0)
            except Exception as e:
                logger.error(f"Error reading file: {e}")
                return {
                    "status": False,
                    "error": "File is either password-protected or corrupted",
                }

            if extension == "pdf":
                try:
                    file_stream = io.BytesIO(file_bytes)
                    reader = PdfReader(file_stream)
                    if reader.is_encrypted:
                        try:
                            reader.decrypt("")
                        except Exception:
                            return {
                                "status": False,
                                "error": "File is password-protected",
                            }

                    # Process only the first page
                    text = reader.pages[0].extract_text() if reader.pages else ""
                    text = text.strip() if text else ""
                    if not text:
                        return {"status": False, "error": "File is empty or corrupted"}

                    return {"status": True}

                except PdfReadError:
                    return {"status": False, "error": "Invalid or corrupted PDF file"}
                except Exception as e:
                    return {
                        "status": False,
                        "error": f"Unexpected error: {str(e)}",
                    }

            elif extension == "docx":
                try:
                    doc = Document(io.BytesIO(file_bytes))
                    has_text = any(p.text.strip() for p in doc.paragraphs[:5])
                    has_tables = len(doc.tables) > 0
                    if not has_text and not has_tables:
                        return {
                            "status": False,
                            "error": "DOCX file is empty or corrupted",
                        }
                except Exception as e:
                    error_message = str(e).lower()
                    if "encrypted" in error_message or "password" in error_message:
                        return {"status": False, "error": "File is password-protected"}
                    return {"status": False, "error": "Invalid DOCX file"}

            elif extension == "txt":
                try:
                    content = file_bytes.decode("utf-8")
                    if not content.strip():
                        return {
                            "status": False,
                            "error": "Text file is empty or corrupted",
                        }
                except Exception:
                    return {"status": False, "error": "Invalid text file"}

            elif extension == "rtf":
                try:
                    from striprtf.striprtf import rtf_to_text

                    snippet = rtf_to_text(file_bytes.decode("utf-8", errors="ignore"))
                    if not snippet.strip():
                        return {
                            "status": False,
                            "error": "RTF file is empty or corrupted",
                        }
                except Exception:
                    return {"status": False, "error": "Invalid RTF file"}

            return {"status": True}

        except Exception:
            return {"status": False, "error": "Unknown error while checking the file"}

    def _generate_unique_name(self, org):
        """Generate the next auto-increment name "Knowledge Base - N" for an organization."""
        existing = KnowledgeBaseFile.objects.filter(
            name__startswith="Knowledge Base -", organization=org
        ).values_list("name", flat=True)

        used_numbers = set()
        for name in existing:
            try:
                num = int(name.split("-")[1])
                used_numbers.add(num)
            except (IndexError, ValueError):
                continue

        next_number = 1
        while next_number in used_numbers:
            next_number += 1

        return f"Knowledge Base - {next_number}"

    def upload_created_files(self, file_paths, kb_id, org):
        if not file_paths:
            return None

        max_workers = max(1, min(len(file_paths), 10))
        futures = {}
        uploaded_file_paths = {}
        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            for file_id, file_path in file_paths.items():
                futures[
                    executor.submit(upload_file_to_s3, file_path, kb_id, file_id)
                ] = file_id

            for future in as_completed(futures):
                file_id = futures[future]
                try:
                    result = future.result()
                    uploaded_file_paths[file_id] = result
                except Exception as e:
                    logger.info(f"Error in uploading file '{file_id}' to s3: {str(e)}")

        if uploaded_file_paths:
            ingest_files_to_s3.delay(uploaded_file_paths, str(kb_id), str(org))

    # Api for fetching sdk code
    @swagger_auto_schema(
        responses={
            200: LegacyKnowledgeBaseSdkCodeResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        }
    )
    def get(self, request, *args, **kwargs):
        try:
            name = request.query_params.get("name", "")
            kb_type = request.query_params.get("type", "create")
            # The example writes the name as a Python string literal; a JSON
            # string is one, with any quote or backslash in the name escaped.
            name_literal = json.dumps(name, ensure_ascii=False)

            if kb_type == "create":
                code = CREATE_KB_SDK_CODE.format(
                    SDK_API_KEY_PLACEHOLDER,
                    SDK_SECRET_KEY_PLACEHOLDER,
                    sdk_base_url_export(),
                    SDK_API_KEY_PLACEHOLDER,
                    SDK_SECRET_KEY_PLACEHOLDER,
                    name_literal,
                )
            else:
                code = UPDATE_KB_SDK_CODE.format(
                    SDK_API_KEY_PLACEHOLDER,
                    SDK_SECRET_KEY_PLACEHOLDER,
                    sdk_base_url_export(),
                    name,
                    SDK_API_KEY_PLACEHOLDER,
                    SDK_SECRET_KEY_PLACEHOLDER,
                    name_literal,
                )
            response = {
                "code": code,
            }
            return self._gm.success_response(response)

        except Exception as e:
            logger.exception(f"Error in getting the kb sdk code: {e}")
            return self._gm.internal_server_error_response(
                "Error in getting the kb sdk code"
            )

    @validated_request(
        request_serializer=LegacyKnowledgeBaseMutationRequestSerializer,
        responses={
            200: LegacyKnowledgeBaseCreateResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
    )
    def post(self, request, *args, **kwargs):
        try:
            start_time = time.time()
            logger.info(f"START TIME: {str(start_time)}")
            org = getattr(request, "organization", None) or request.user.organization
            kb_name = None

            data = request.validated_data
            created_by = User.objects.get(id=request.user.id).name
            uploaded_files = request.FILES.getlist("file")
            file_names = {file.name for file in uploaded_files}
            if len(file_names) != len(uploaded_files):
                return self._gm.bad_request(get_error_message("DUPLICATE_FILES"))

            updated_size = self.calculate_total_size(uploaded_files)
            if updated_size > MAX_KB_SIZE:
                return self._gm.bad_request(get_error_message("MAX_KB_SIZE_EXCEEDED"))

            entitlements_checked = False
            try:
                from ee.usage.services.entitlements import Entitlements

                kb_count = KnowledgeBaseFile.objects.filter(
                    organization=org, deleted=False
                ).count()
                if Entitlements is not None:
                    ent_check = Entitlements.can_create(
                        str(org.id), "knowledge_bases", kb_count
                    )
                if not ent_check.allowed:
                    return self._gm.forbidden_response(ent_check.reason)

                if Entitlements is not None:
                    feat_check = Entitlements.check_feature(
                        str(org.id), "has_knowledge_base"
                    )
                    if not feat_check.allowed:
                        return self._gm.forbidden_response(feat_check.reason)
                entitlements_checked = True
            except ImportError:
                pass

            if not entitlements_checked:
                if log_and_deduct_cost_for_resource_request is not None:
                    call_log_row = log_and_deduct_cost_for_resource_request(
                        organization=org,
                        api_call_type=APICallTypeChoices.KNOWLEDGE_BASE.value,
                        workspace=request.workspace,
                    )
                    if (
                        call_log_row is None
                        or call_log_row.status
                        == APICallStatusChoices.RESOURCE_LIMIT.value
                    ):
                        return self._gm.too_many_requests(
                            get_error_message("KB_CREATION_LIMIT_REACHED")
                        )
                    call_log_row.status = APICallStatusChoices.SUCCESS.value
                    call_log_row.save()

            # Validate ALL files FIRST (before creating KB)
            # Uses is_file_readable for full validation (password check, content parsing)
            validation_result = self.validate_all_files(uploaded_files)
            if not validation_result["valid"]:
                return self._gm.bad_request(
                    {
                        "message": "Some files could not be processed",
                        "not_uploaded": True,
                        "files": validation_result["files_with_issues"],
                    }
                )

            with transaction.atomic():
                # Generate KB name first
                if not data.get("name"):
                    kb_name = self._generate_unique_name(org)

                final_kb_name = data.get("name") if not kb_name else kb_name

                if KnowledgeBaseFile.objects.filter(
                    name=final_kb_name.strip() if final_kb_name else final_kb_name,
                    organization=org,
                ).exists():
                    return self._gm.bad_request(
                        get_error_message("KNOWLEDGE_BASE_ALREADY_EXISTS")
                    )

                # All files are valid - create KB
                kb = KnowledgeBaseFile.objects.create(
                    organization=org,
                    created_by=created_by,
                    name=final_kb_name,
                    size=updated_size,
                )

                # Create file records and start S3 upload (fire-and-forget)
                created_files = self.create_files_and_upload(
                    uploaded_files, created_by, kb.id, org_id=str(org.id)
                )

                kb.files.set(Files.objects.filter(id__in=created_files["files"]))
                kb.save()

                # Schedule ingestion after transaction commits
                schedule_kb_ingestion_on_commit(
                    created_files.get("file_metadata", {}),
                    kb.id,
                    org.id,
                )

            end_time = time.time()
            logger.info(f"END TIME: {str(end_time)}")
            logger.info(f"RESPONSE TIME {str(end_time - start_time)}")

            if request.headers.get("X-Api-Key") is not None:
                properties = get_mixpanel_properties(
                    user=request.user,
                    knowledge_base=kb,
                    file_ids=created_files["files"],
                )
                track_mixpanel_event(MixpanelEvents.SDK_KB_CREATE.value, properties)

            response_data = {
                "detail": "Creating Knowledge Base",
                "kb_id": kb.id,
                "kb_name": kb.name,
                "file_ids": created_files["files"],
            }

            return self._gm.success_response(response_data)

        except Exception as e:
            logger.exception(f"Error in creating the knowledge base: {str(e)}")
            return self._gm.bad_request(
                get_error_message("FAILED_TO_CREATE_KNOWLEDGE_BASE")
            )

    # Update knowledge base name and/or Add files
    @validated_request(
        request_serializer=LegacyKnowledgeBaseMutationRequestSerializer,
        responses={
            200: LegacyKnowledgeBaseMutationResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
    )
    def patch(self, request, *args, **kwargs):
        try:
            org = getattr(request, "organization", None) or request.user.organization
            request_data = request.validated_data
            kb_id = request_data.get("kb_id")
            files = request.FILES.getlist("file")
            kb_name = None
            user = request.user.name

            if not kb_id or not org:
                return self._gm.bad_request(
                    get_error_message("MISSING_KNOWLEDGE_BASE_ID_OR_ORGANIZATION")
                )

            kb_instance = KnowledgeBaseFile.objects.filter(
                id=kb_id, organization=org, deleted=False
            ).first()
            if not kb_instance:
                return self._gm.bad_request(
                    get_error_message("KNOWLEDGE_BASE_NOT_FOUND")
                )

            # No feature check here: KB PATCH is oss_baseline — only CREATE
            # is entitlement-gated (test_kb_patch_is_oss_baseline locks this).

            file_names = {file.name for file in files}
            if len(file_names) != len(files):
                return self._gm.bad_request(get_error_message("DUPLICATE_FILES"))

            updated_size = self.calculate_total_size(files, kb_id)
            if updated_size > MAX_KB_SIZE:
                return self._gm.bad_request(get_error_message("MAX_KB_SIZE_EXCEEDED"))

            # A file that failed does not block adding a file of the same name.
            if (
                Files.objects.filter(
                    knowledge_base_files__id=kb_id,
                    name__in=list(file_names),
                    knowledge_base_files__organization=org,
                )
                .exclude(status=StatusType.FAILED.value)
                .exists()
            ):
                return self._gm.bad_request(get_error_message("FILE_ALREADY_EXISTS"))

            requested_name = request_data.get("name")
            if isinstance(requested_name, str):
                requested_name = requested_name.strip()

            if requested_name and requested_name != kb_instance.name.strip():
                kb_name = requested_name

                if KnowledgeBaseFile.objects.filter(
                    name=kb_name, organization=org, deleted=False
                ).exists():
                    return self._gm.bad_request(
                        get_error_message("KNOWLEDGE_BASE_ALREADY_EXISTS")
                    )

            # Validate ALL files FIRST (same as POST)
            if files:
                validation_result = self.validate_all_files(files)
                if not validation_result["valid"]:
                    return self._gm.bad_request(
                        {
                            "message": "Some files could not be processed",
                            "not_uploaded": True,
                            "files": validation_result["files_with_issues"],
                        }
                    )

            with transaction.atomic():
                kb_instance.name = kb_name if kb_name else kb_instance.name
                if files:
                    # All files valid - create records and start S3 upload
                    created_files = self.create_files_and_upload(
                        files, user, kb_instance.id, org_id=str(org.id)
                    )

                    kb_instance.files.add(
                        *Files.objects.filter(id__in=created_files["files"])
                    )
                    kb_instance.size = updated_size

                    # Schedule ingestion after transaction commits
                    schedule_kb_ingestion_on_commit(
                        created_files.get("file_metadata", {}),
                        kb_instance.id,
                        org.id,
                    )

                kb_instance.save()

            response_data = KnowledgeBaseFileSerializer(kb_instance).data
            return self._gm.success_response(response_data)

        except Exception as e:
            logger.exception(f"Error in updating the knowledge base: {str(e)}")
            return self._gm.bad_request(
                get_error_message("FAILED_TO_UPDATE_KNOWLEDGE_BASE")
            )

    # Delete knowledge base
    @validated_request(
        request_serializer=LegacyKnowledgeBaseBulkDeleteRequestSerializer,
        responses={
            200: ModelHubStringResultResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
        strict_request_validation=False,
    )
    def delete(self, request, *args, **kwargs):
        try:
            kb_ids = request.data.get("kb_ids", [])
            org = getattr(request, "organization", None) or request.user.organization

            if not kb_ids or not org:
                return self._gm.bad_request(
                    get_error_message("MISSING_KNOWLEDGE_BASE_ID_OR_ORGANIZATION")
                )

            target_kbs = KnowledgeBaseFile.objects.filter(
                id__in=kb_ids,
                organization=org,
                deleted=False,
            )
            target_kb_ids = list(target_kbs.values_list("id", flat=True))

            if target_kb_ids:
                # Cancel ingestion workflows for KBs in PROCESSING state
                processing_kbs = target_kbs.filter(
                    id__in=kb_ids,
                    organization=org,
                    status=StatusType.PROCESSING.value,
                ).values_list("id", flat=True)

                for kb_id in processing_kbs:
                    cancel_kb_ingestion_workflow(kb_id)

                remove_kb_files.delay(
                    None, str(org.id), [str(kb_id) for kb_id in target_kb_ids]
                )
                KnowledgeBaseFile.objects.filter(id__in=target_kb_ids).update(
                    deleted=True,
                    deleted_at=timezone.now(),
                )
            return self._gm.success_response("Successfully deleted the Knowledge Base")

        except Exception as e:
            logger.exception(f"Error in deleting the knowledge base: {str(e)}")
            return self._gm.bad_request(
                get_error_message("FAILED_TO_DELETE_KNOWLEDGE_BASE")
            )


class GetKnowledgeBaseDetailsView(APIView):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    # List knowledge base table data
    @swagger_auto_schema(
        responses={
            200: LegacyKnowledgeBaseTableResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        }
    )
    def get(self, request, *args, **kwargs):
        try:
            org = _request_organization(request)
            query_serializer = LegacyKnowledgeBaseTableQuerySerializer(
                data=request.query_params
            )
            if not query_serializer.is_valid():
                return self._gm.bad_request(query_serializer.errors)
            query_data = query_serializer.validated_data

            search = query_data.get("search", None)
            sort_config = query_data.get("sort", [])
            page_number = query_data["page_number"]
            page_size = query_data["page_size"]

            if search:
                try:
                    search = json.loads(search)
                except json.JSONDecodeError:
                    pass

            start = page_size * page_number
            end = start + page_size

            if not org:
                return self._gm.bad_request(
                    get_error_message("ORGANIZATION_ID_MISSING")
                )

            else:
                required_columns = [
                    "id",
                    "name",
                    "files_uploaded",
                    "status",
                    "updated_at",
                    "created_by",
                ]
                column_config = [
                    {"id": f"column_{i}", "name": col}
                    for i, col in enumerate(required_columns)
                ]
                kb_workspace_filter = _request_workspace_filter(request)
                kbs = KnowledgeBaseFile.objects.filter(
                    kb_workspace_filter, organization_id=org.id, deleted=False
                ).prefetch_related("files")
                if not kbs:
                    if KnowledgeBaseFile.all_objects.filter(
                        kb_workspace_filter, organization=org, deleted=True
                    ).exists():
                        return self._gm.success_response(
                            {"column_config": column_config}
                        )
                    else:
                        return self._gm.success_response({})

                if search:
                    kbs = kbs.filter(name__icontains=search)

                serializer = KnowledgeBaseFileSerializer(kbs, many=True)

                response = {}
                data = serializer.data
                col_type = {
                    "name": DataTypeChoices.TEXT.value,
                    "files_uploaded": DataTypeChoices.INTEGER.value,
                    "status": DataTypeChoices.TEXT.value,
                    "updated_at": DataTypeChoices.DATETIME.value,
                    "created_by": DataTypeChoices.TEXT.value,
                }

                if sort_config:
                    sort_data = data
                    for sort_item in sort_config:
                        try:
                            column_id = sort_item.get("column_id")
                            sort_type = sort_item.get("type")
                            reverse = sort_type == "descending"

                            if not column_id or not sort_type:
                                continue

                            if column_id not in col_type.keys():
                                return self._gm.bad_request(
                                    "Invalid Column ID for sorting."
                                )

                            column_type = col_type.get(column_id)
                            if column_type == DataTypeChoices.TEXT.value:
                                sort_data = sorted(
                                    data,
                                    key=lambda x: x[column_id] or "",
                                    reverse=reverse,
                                )

                            elif column_type == DataTypeChoices.INTEGER.value:
                                sort_data = sorted(
                                    data, key=lambda x: len(x["files"]), reverse=reverse
                                )

                            elif column_type == DataTypeChoices.DATETIME.value:
                                sort_data = sorted(
                                    data,
                                    key=lambda x: (
                                        datetime.strptime(
                                            x[column_id], "%Y-%m-%dT%H:%M:%S.%fZ"
                                        )
                                        if x.get(column_id)
                                        else datetime.min
                                    ),
                                    reverse=reverse,
                                )

                        except Exception as e:
                            logger.exception(f"Error in sorting: {e}")

                    table_data = sort_data[start:end]
                else:
                    table_data = data[start:end]

                table_rows = []
                for entry in table_data:
                    table_rows.append(
                        {
                            "id": entry["id"],
                            "name": entry["name"],
                            "files_uploaded": len(entry["files"]),
                            "status": entry["status"],
                            "error": (
                                entry.get("last_error", None)
                                if entry["status"]
                                not in [
                                    StatusType.COMPLETED.value,
                                    StatusType.PROCESSING.value,
                                ]
                                else None
                            ),
                            "updated_at": entry["updated_at"],
                            "created_by": entry["created_by"],
                        }
                    )

                response = {"table_data": table_rows, "total_rows": len(data)}
            return self._gm.success_response(response)
        except Exception as e:
            logger.exception(f"Error in fetching knowledge bases: {str(e)}")
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_GET_KNOWLEDGE_BASE")
            )


class ListKnowledgeBaseDetailsView(APIView):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    # List knowledge base in org for dropdowns
    @swagger_auto_schema(
        responses={
            200: LegacyKnowledgeBaseListResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        }
    )
    def get(self, request, *args, **kwargs):
        try:
            org = _request_organization(request)
            if not org:
                return self._gm.success_response({"table_data": []})
            search = request.GET.get("search", None)

            status = request.GET.get("status", False)
            kbs = KnowledgeBaseFile.objects.filter(
                _request_workspace_filter(request),
                organization_id=org.id,
                deleted=False,
            )
            if search:
                kbs = kbs.filter(name__icontains=search)

            if status:
                kbs = list(
                    kbs.filter(status=StatusType.COMPLETED.value).values("id", "name")
                )
            else:
                kbs = list(kbs.values("id", "name"))

            table_rows = [
                {
                    "id": entry["id"],
                    "name": entry["name"],
                }
                for entry in kbs
            ]

            response = {
                "table_data": table_rows,
            }
            return self._gm.success_response(response)
        except Exception as e:
            logger.exception(f"Error in fetching knowledge bases: {str(e)}")
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_GET_KNOWLEDGE_BASE")
            )


class ExistingKnowledgeBaseView(APIView):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    # List files present in the KB
    @validated_request(
        request_serializer=LegacyKnowledgeBaseFilesRequestSerializer,
        responses={
            200: LegacyKnowledgeBaseFilesResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
    )
    def post(self, request, *args, **kwargs):
        try:
            org = _request_organization(request)
            request_data = request.validated_data
            kb_id = request_data.get("kb_id", None)
            search = request_data.get("search", None)
            sort_config = request_data.get("sort", [])
            page_number = request_data.get("page_number", 0)
            page_size = request_data.get("page_size", 10)

            if not kb_id or not org:
                return self._gm.bad_request(
                    get_error_message("MISSING_KNOWLEDGE_BASE_ID_OR_ORGANIZATION")
                )
            kb = KnowledgeBaseFile.objects.prefetch_related("files").filter(
                _request_workspace_filter(request),
                id=kb_id,
                organization=org,
                deleted=False,
            )

            if not kb:
                return self._gm.bad_request(
                    get_error_message("KNOWLEDGE_BASE_NOT_FOUND")
                )

            files = (
                kb.first().files.filter(
                    Q(name__icontains=search) & ~Q(status=StatusType.DELETING.value)
                )
                if search
                else kb.first().files.exclude(status=StatusType.DELETING.value)
            )
            serializer = FileSerializer(files, many=True)

            data = serializer.data
            start = page_size * page_number
            end = start + page_size if start + page_size < len(data) else len(data)

            col_type = {
                "name": DataTypeChoices.TEXT.value,
                "file_size": DataTypeChoices.INTEGER.value,
                "status": DataTypeChoices.TEXT.value,
                "updated_at": DataTypeChoices.DATETIME.value,
                "updated_by": DataTypeChoices.TEXT.value,
            }

            def file_metadata(entry):
                metadata = entry["metadata"]
                return metadata if isinstance(metadata, dict) else json.loads(metadata)

            if sort_config:
                sort_data = data
                for sort_item in sort_config:
                    try:
                        column_id = sort_item.get("column_id")
                        sort_type = sort_item.get("type")
                        reverse = sort_type == "descending"

                        if not column_id or not sort_type:
                            continue

                        if column_id not in col_type.keys():
                            return self._gm.bad_request(
                                "Invalid Column ID for sorting."
                            )

                        column_type = col_type.get(column_id)
                        if column_type == DataTypeChoices.TEXT.value:
                            sort_data = sorted(
                                data, key=lambda x: x[column_id] or "", reverse=reverse
                            )

                        elif column_type == DataTypeChoices.INTEGER.value:
                            sort_data = sorted(
                                data,
                                key=lambda x: file_metadata(x).get("size", 0),
                                reverse=reverse,
                            )

                        elif column_type == DataTypeChoices.DATETIME.value:
                            sort_data = sorted(
                                data,
                                key=lambda x: (
                                    datetime.strptime(
                                        x[column_id], "%Y-%m-%dT%H:%M:%S.%fZ"
                                    )
                                    if x.get(column_id)
                                    else datetime.min
                                ),
                                reverse=reverse,
                            )

                    except Exception as e:
                        logger.exception(f"Error in sorting: {e}")

                table_data = sort_data[start:end]
            else:
                table_data = data[start:end]

            table_rows = []
            for entry in table_data:
                if entry.get("status") == StatusType.DELETING.value:
                    continue
                metadata = file_metadata(entry)
                size = metadata.get("size", 0)
                error = metadata.get("error", None)
                table_rows.append(
                    {
                        "id": entry["id"],
                        "name": entry["name"],
                        "file_size": size,
                        "status": entry["status"],
                        "updated": entry["updated_at"],
                        "updated_by": entry["updated_by"],
                    }
                )
                if error is not None:
                    table_rows[-1]["error"] = error

            kb_obj = kb.first()
            active_kb_files = kb_obj.files.filter(deleted=False)
            processing_files = active_kb_files.filter(
                status=StatusType.PROCESSING.value
            ).count()
            deleting_files = active_kb_files.filter(
                status=StatusType.DELETING.value
            ).count()
            failed_files = active_kb_files.filter(
                status__in=[StatusType.FAILED.value, StatusType.ERROR.value]
            ).count()
            completed_files = active_kb_files.filter(
                status=StatusType.COMPLETED.value
            ).count()

            count = 0
            if deleting_files > 0:
                count = deleting_files
                kb_status = StatusType.DELETING.value
            elif processing_files > 0:
                count = processing_files
                kb_status = StatusType.PROCESSING.value
            elif failed_files > 0 and completed_files == 0:
                count = failed_files
                kb_status = StatusType.FAILED.value
            elif failed_files > 0 and completed_files > 0:
                count = failed_files
                kb_status = StatusType.PARTIAL_COMPLETED.value
            elif completed_files > 0:
                kb_status = StatusType.COMPLETED.value
            else:
                kb_status = (
                    kb_obj.status if kb_obj is not None else None
                ) or StatusType.NOT_STARTED.value

            response = {
                "table_data": table_rows,
                # Capture the full filtered selection, not only the current page.
                "matching_file_ids": [entry["id"] for entry in data],
                "last_updated": kb_obj.updated_at if kb_obj is not None else None,
                "status": kb_status,
                "status_count": count,
                "total_rows": len(data),
            }

            return self._gm.success_response(response)
        except Exception as e:
            logger.exception(f"Error in fetching the knowledge base: {str(e)}")
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_GET_KNOWLEDGE_BASE")
            )

    # This POST only reads files/status. Mark the handler, not the mixed
    # read/delete view, and preserve the existing JSON-body validation.
    post._read_query_post = True

    # Delete files from kb
    @validated_request(
        request_serializer=LegacyKnowledgeBaseFileDeleteRequestSerializer,
        responses={
            200: ModelHubStringResultResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
        strict_request_validation=False,
    )
    def delete(self, request, *args, **kwargs):
        try:
            org = getattr(request, "organization", None) or request.user.organization
            kb_id = request.data.get("kb_id", None)
            delete_all = request.data.get("delete_all", False)
            file_ids = request.data.get("file_ids", [])
            excluded_file_ids = request.data.get("excluded_file_ids", [])
            file_names = request.data.get("file_names", [])

            if not kb_id or not org:
                return self._gm.bad_request(
                    get_error_message("MISSING_KNOWLEDGE_BASE_ID_OR_ORGANIZATION")
                )

            kb = (
                KnowledgeBaseFile.objects.prefetch_related("files")
                .filter(
                    id=kb_id,
                    organization=org,
                    deleted=False,
                )
                .first()
            )
            if not kb:
                return self._gm.bad_request(
                    get_error_message("KNOWLEDGE_BASE_NOT_FOUND")
                )

            kb_files = kb.files.exclude(status=StatusType.DELETING.value)

            # Case 1: Delete all files except excluded ones
            if delete_all:
                deleted_files = kb_files
                if excluded_file_ids:
                    deleted_files = deleted_files.exclude(id__in=excluded_file_ids)
            # Case 2: Delete specific files by IDs or names
            else:
                if file_ids:
                    deleted_files = kb_files.filter(id__in=file_ids)
                    found_file_ids = {
                        str(file_id)
                        for file_id in deleted_files.values_list("id", flat=True)
                    }
                    requested_file_ids = {str(file_id) for file_id in file_ids}
                    if found_file_ids != requested_file_ids:
                        return self._gm.bad_request(
                            get_error_message("INVALID_FILES_PROVIDED")
                        )
                elif file_names:
                    deleted_files = kb_files.filter(name__in=file_names)
                    found_file_names = set(deleted_files.values_list("name", flat=True))
                    requested_file_names = set(file_names)
                    if found_file_names != requested_file_names:
                        return self._gm.bad_request(
                            get_error_message("INVALID_FILES_PROVIDED")
                        )
                else:
                    return self._gm.bad_request(
                        get_error_message("MISSING_FILE_IDS_OR_NAMES")
                    )

            deleted_file_ids = list(deleted_files.values_list("id", flat=True))
            Files.objects.filter(id__in=deleted_file_ids).update(
                status=StatusType.DELETING.value
            )
            remove_kb_files.delay(deleted_file_ids, str(org.id), kb_id)

            return self._gm.success_response("Deleting selected files")
        except Exception as e:
            logger.exception(f"Error in deleting the knowledge base files: {str(e)}")
            return self._gm.bad_request(
                get_error_message("FAILED_TO_DELETE_KNOWLEDGE_BASE_FILES")
            )


class GetDatasetExplanationSummary(APIView):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    @swagger_auto_schema(
        responses={
            200: DatasetExplanationSummaryResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        }
    )
    def get(self, request, dataset_id):
        try:
            dataset = _request_dataset_queryset(request).filter(id=dataset_id).first()
            if not dataset:
                return self._gm.not_found(get_error_message("DATASET_NOT_FOUND"))

            eval_reasons = dataset.eval_reasons
            eval_reason_last_updated = dataset.eval_reason_last_updated
            status = dataset.eval_reason_status

            row_count = Row.objects.filter(dataset=dataset, deleted=False).count()

            if row_count < MIN_ROWS_FOR_CRITICAL_ISSUES:
                status = EvalExplanationSummaryStatus.INSUFFICIENT_DATA
                dataset.eval_reason_status = status
                dataset.save(update_fields=["eval_reason_status"])
            elif eval_reason_last_updated is None:
                dataset.eval_reason_status = EvalExplanationSummaryStatus.PENDING
                dataset.save(update_fields=["eval_reason_status"])
                get_explanation_summary.delay(str(dataset.id))

            return self._gm.success_response(
                {
                    "response": eval_reasons,
                    "last_updated": eval_reason_last_updated,
                    "status": status,
                    "row_count": row_count,
                    "min_rows_required": MIN_ROWS_FOR_CRITICAL_ISSUES,
                }
            )

        except Exception as e:
            logger.exception(
                f"Error getting explanation summary: {e}", dataset_id=dataset_id
            )
            return self._gm.bad_request(
                get_error_message("UNABLE_TO_FETCH_EVAL_REASON_SUMMARY")
            )


class RefreshDatasetExplanationSummary(APIView):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    @validated_request(
        request_serializer=ModelHubEmptyRequestSerializer,
        responses={
            200: DatasetExplanationSummaryResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
    )
    def post(self, request, dataset_id):
        try:
            dataset = _request_dataset_queryset(request).filter(id=dataset_id).first()
            if not dataset:
                return self._gm.not_found(get_error_message("DATASET_NOT_FOUND"))

            row_count = Row.objects.filter(dataset=dataset, deleted=False).count()

            if row_count < MIN_ROWS_FOR_CRITICAL_ISSUES:
                dataset.eval_reason_status = (
                    EvalExplanationSummaryStatus.INSUFFICIENT_DATA
                )
                dataset.save(update_fields=["eval_reason_status"])
                return self._gm.success_response(
                    {
                        "response": dataset.eval_reasons,
                        "last_updated": dataset.eval_reason_last_updated,
                        "status": dataset.eval_reason_status,
                        "row_count": row_count,
                        "min_rows_required": MIN_ROWS_FOR_CRITICAL_ISSUES,
                    }
                )

            dataset.eval_reason_status = EvalExplanationSummaryStatus.PENDING
            dataset.save(update_fields=["eval_reason_status"])

            get_explanation_summary.delay(str(dataset.id))

            return self._gm.success_response(
                {
                    "response": dataset.eval_reasons,
                    "last_updated": dataset.eval_reason_last_updated,
                    "status": dataset.eval_reason_status,
                    "row_count": row_count,
                    "min_rows_required": MIN_ROWS_FOR_CRITICAL_ISSUES,
                }
            )

        except Exception as e:
            logger.exception(
                f"Error refreshing explanation summary: {e}", dataset_id=dataset_id
            )
            return self._gm.bad_request(
                get_error_message("UNABLE_TO_FETCH_EVAL_REASON_SUMMARY")
            )


def get_json_column_schemas(dataset):
    """
    Get JSON schemas and images metadata for columns in a dataset.
    Used for autocomplete suggestions when accessing JSON properties
    and for indexed access to images columns.

    Args:
        dataset: Dataset model instance

    Returns:
        dict: JSON schemas keyed by column ID
    """
    from model_hub.utils.json_path_resolver import (
        extract_json_schema_for_column,
        parse_json_safely,
    )

    # Get JSON-type columns + text columns that may contain JSON values
    json_columns = Column.objects.filter(
        dataset=dataset,
        data_type__in=["json", "text"],
        deleted=False,
    )

    result = {}

    for column in json_columns:
        # Check if schema already exists in metadata
        metadata = column.metadata or {}
        json_schema = metadata.get("json_schema")

        if json_schema and (
            json_schema.get("keys") or json_schema.get("max_array_count")
        ):
            # Use cached schema
            entry = {
                "name": column.name,
                "keys": json_schema.get("keys", []),
                "sample": json_schema.get("sample"),
            }
            if json_schema.get("max_array_count"):
                entry["max_array_count"] = json_schema["max_array_count"]
            result[str(column.id)] = entry
        else:
            # Extract schema from cells. For text columns, check a small
            # sample first to avoid wasting time on non-JSON content.
            base_qs = (
                Cell.objects.filter(column=column, deleted=False)
                .exclude(value__isnull=True)
                .exclude(value="")
            )

            if column.data_type == "text":
                # Quick check: peek at first 3 non-empty cells
                peek = list(base_qs.values_list("value", flat=True)[:3])
                has_json = any(parse_json_safely(v)[1] for v in peek)
                if not has_json:
                    continue
                sample_cells = list(base_qs.values_list("value", flat=True)[:500])
            else:
                sample_cells = list(base_qs.values_list("value", flat=True)[:500])

            if sample_cells:
                schema = extract_json_schema_for_column(list(sample_cells))

                if schema.get("keys") or schema.get("max_array_count"):
                    # Store schema in column metadata
                    metadata["json_schema"] = schema
                    column.metadata = metadata
                    column.save(update_fields=["metadata"])

                    entry = {
                        "name": column.name,
                        "keys": schema.get("keys", []),
                        "sample": schema.get("sample"),
                    }
                    if schema.get("max_array_count"):
                        entry["max_array_count"] = schema["max_array_count"]
                    result[str(column.id)] = entry

    # Get images-type columns and calculate max_images_count
    images_columns = Column.objects.filter(
        dataset=dataset,
        data_type=DataTypeChoices.IMAGES.value,
        deleted=False,
    )

    for column in images_columns:
        try:
            # Get all cell values for this column and find max array length
            images_cells = (
                Cell.objects.filter(
                    column=column,
                    deleted=False,
                    status=CellStatus.PASS.value,
                )
                .exclude(value__isnull=True)
                .exclude(value="")
            )

            max_count = 0
            for cell in images_cells[:500]:  # Limit to first 500 cells for performance
                try:
                    images_list = (
                        json.loads(cell.value)
                        if isinstance(cell.value, str)
                        else cell.value
                    )
                    if isinstance(images_list, list):
                        max_count = max(max_count, len(images_list))
                except (json.JSONDecodeError, TypeError):
                    pass

            if max_count > 0:
                result[str(column.id)] = {
                    "name": column.name,
                    "max_images_count": max_count,
                }
        except Exception as e:
            logger.warning(
                f"Error calculating max_images_count for column {column.id}: {e}"
            )

    return result


class GetJsonColumnSchemaView(APIView):
    """
    API endpoint to get JSON schemas and images metadata for columns in a dataset.
    Used by frontend for autocomplete suggestions when accessing JSON properties
    and for indexed access to images columns.

    Returns:
    - For JSON-type columns: schema from Column.metadata["json_schema"] with keys for autocomplete
    - For images-type columns: max_images_count for indexed access (e.g., images[0], images[1])

    If schema not yet extracted, computes it from sample cells and stores it.
    """

    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    @swagger_auto_schema(
        responses={
            200: DatasetJsonSchemaResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
            503: ModelHubErrorResponseSerializer,
        }
    )
    def get(self, request, dataset_id, *args, **kwargs):
        dataset = get_object_or_404(
            _request_dataset_queryset(request),
            id=dataset_id,
        )

        result = get_json_column_schemas(dataset)
        return self._gm.success_response(result)


class KnowledgeBaseReadinessView(APIView):
    """GET /model-hub/knowledge-base/readiness/ - Report embedding service readiness."""

    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    @validated_request(
        responses={
            200: KnowledgeBaseReadinessResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
    )
    def get(self, request, *args, **kwargs):
        from agentic_eval.core.embeddings.serving_client import (
            SERVING_UNAVAILABLE_MESSAGE,
            serving_available,
        )

        ready = bool(serving_available())
        return self._gm.success_response(
            {
                "ready": ready,
                "message": "" if ready else SERVING_UNAVAILABLE_MESSAGE,
            }
        )


class KnowledgeBaseRetryIndexingView(APIView):
    """POST /model-hub/knowledge-base/files/retry/ - Re-index failed KB files."""

    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    @validated_request(
        request_serializer=KnowledgeBaseRetryRequestSerializer,
        responses={
            200: KnowledgeBaseRetryResponseSerializer,
            503: MODEL_HUB_ERROR_RESPONSES[500],
            **MODEL_HUB_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    def post(self, request, *args, **kwargs):
        from agentic_eval.core.embeddings.serving_client import (
            SERVING_UNAVAILABLE_MESSAGE,
            serving_available,
        )

        org = getattr(request, "organization", None) or request.user.organization
        workspace = getattr(request, "workspace", None)
        if org is None:
            return self._gm.bad_request(
                get_error_message("MISSING_KNOWLEDGE_BASE_ID_OR_ORGANIZATION")
            )

        data = request.validated_data
        kb_id = data["kb_id"]
        requested_file_ids = data.get("file_ids") or []

        kb_qs = KnowledgeBaseFile.objects.filter(
            id=kb_id, organization=org, deleted=False
        )
        if workspace is not None:
            kb_qs = kb_qs.filter(Q(workspace=workspace) | Q(workspace__isnull=True))
        kb = kb_qs.first()
        if kb is None:
            return self._gm.not_found(get_error_message("KNOWLEDGE_BASE_NOT_FOUND"))

        if not serving_available():
            return Response(
                {"status": False, "result": SERVING_UNAVAILABLE_MESSAGE},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )

        # Only failed files are re-ingested; re-running a completed or
        # processing file would duplicate its chunks.
        files_qs = kb.files.filter(status=StatusType.FAILED.value)
        if requested_file_ids:
            files_qs = files_qs.filter(id__in=requested_file_ids)

        target_files = list(files_qs.order_by("id")[:100])
        if not target_files:
            return self._gm.bad_request("No failed files found to retry.")

        file_metadata = {}
        retried_ids = []
        with transaction.atomic():
            for file_obj in target_files:
                ext = (
                    file_obj.name.split(".")[-1].lower()
                    if "." in (file_obj.name or "")
                    else ""
                )
                meta_obj = {}
                if isinstance(file_obj.metadata, dict):
                    meta_obj = dict(file_obj.metadata)
                elif isinstance(file_obj.metadata, str):
                    try:
                        parsed = json.loads(file_obj.metadata)
                        if isinstance(parsed, dict):
                            meta_obj = parsed
                    except (ValueError, TypeError):
                        meta_obj = {}
                meta_obj.pop("error", None)
                file_obj.status = StatusType.PROCESSING.value
                file_obj.metadata = json.dumps(meta_obj)
                file_obj.save(update_fields=["status", "metadata", "updated_at"])
                file_metadata[str(file_obj.id)] = {
                    "name": file_obj.name,
                    "extension": ext,
                }
                retried_ids.append(str(file_obj.id))

            kb.status = StatusType.PROCESSING.value
            kb.last_error = None
            kb.save(update_fields=["status", "last_error", "updated_at"])

            schedule_kb_ingestion_on_commit(file_metadata, kb.id, org.id)

        return self._gm.success_response(
            {
                "kb_id": str(kb.id),
                "retried_file_ids": retried_ids,
                "detail": "Re-indexing started",
            }
        )


ExistingKnowledgeBaseView.post._read_query_post = True
