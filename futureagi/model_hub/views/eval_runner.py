import inspect
import json
import re
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextvars import ContextVar
from copy import deepcopy
from datetime import datetime
from types import SimpleNamespace
from typing import Any

import structlog

# from ee.agenthub.feedback_agent_updated.utils import RAG
from django.core.exceptions import ObjectDoesNotExist, ValidationError
from django.db import Error as DjangoDbError
from django.db import close_old_connections, models, transaction
from rest_framework.exceptions import APIException
from rest_framework.generics import CreateAPIView
from rest_framework.permissions import IsAuthenticated
from rest_framework.views import APIView

from agentic_eval.core.embeddings.embedding_manager import EmbeddingManager
from agentic_eval.core.utils.functions import detect_input_type, is_uuid
from agentic_eval.core.utils.model_config import ModelConfigs
from agentic_eval.core_evals.fi_evals import *  # noqa: F403
from agentic_eval.core_evals.fi_evals.grounded.similarity import *  # noqa: F403
from agentic_eval.core_evals.fi_utils.exceptions import EvalConfigError
from analytics.utils import (
    MixpanelEvents,
    MixpanelSources,
    get_mixpanel_properties,
    track_mixpanel_event,
)
from common.utils.data_injection import normalize as _di_normalize
from common.utils.data_injection import reads_full_row
from evaluations.constants import (  # noqa: E402
    AGENT_EVALUATOR_TYPE_ID,
    FUTUREAGI_EVAL_TYPES,
)
from evaluations.engine.billing import (  # noqa: E402
    OWN_KEY_EVENT_PROPERTIES,
    eval_llm_cost,
    is_code_check,
    paid_with_own_key,
)
from evaluations.engine.refusals import (
    INPUT_TOO_LARGE_NOT_SENT,
    input_too_large_refusal,
)
from evaluations.usage_step import (
    activity_event_id,
    log_unreadable_step,
    scheduled_activity,
    usage_event_id_kwargs,
)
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
    DataTypeChoices,
    KnowledgeBaseFile,
    Row,
)
from model_hub.models.evals_metric import (
    EvalTemplate,
    EvalTemplateVersion,
    UserEvalMetric,
)
from model_hub.models.run_prompt import RunPrompter
from model_hub.serializers.contracts import (
    MODEL_HUB_ERROR_RESPONSES,
    CustomEvalTemplateCreateResponseSerializer,
    DatasetEvalStatsResponseSerializer,
    ModelHubStringResultResponseSerializer,
)
from model_hub.serializers.dataset_summary import DatasetSummaryQuerySerializer
from model_hub.serializers.develop_optimisation import UserEvalMetricSerializer
from model_hub.serializers.eval_runner import (
    CustomEvalTemplateCreateSerializer,
    EvalTemplateSerializer,
    EvalUserTemplateSerializer,
)
from model_hub.services import eval_template_audit
from model_hub.services.agent_engine_groups import engine_group, v2_is_on
from model_hub.services.dataset_summary_scope import resolve_summary_row_ids
from model_hub.services.eval_template_audit import audit_eval_template_change
from model_hub.services.http_evaluation_fence import (  # noqa: E402
    fence_http_evaluation_write,
    http_evaluation_write,
)
from model_hub.services.row_failures import EVALUATION_FAILED_MESSAGE  # noqa: E402
from model_hub.utils.eval_input_validation import was_given
from model_hub.utils.eval_metadata import (
    EvaluationMetadataUnavailable,
    read_evaluation_column_types,
    read_evaluation_workspace,
)
from model_hub.utils.eval_prompt_variables import sync_required_keys_from_prompt
from model_hub.utils.eval_result_columns import infer_eval_result_column_data_type
from model_hub.utils.eval_usage_log_config import merge_under_server_fields
from model_hub.utils.eval_version_choices import version_choice_config  # noqa: E402
from model_hub.utils.evals import prepare_user_eval_config  # noqa: E402
from model_hub.utils.evaluation_connections import (  # noqa: E402
    evaluation_connection_budget,
)
from model_hub.utils.feedback_run_scope import (  # noqa: E402
    STARTED_BY_SCHEDULE,
    feedback_workspace_for_run,
)
from model_hub.utils.json_path_resolver import (  # noqa: E402
    parse_json_safely,
    resolve_json_path,
)
from model_hub.utils.workspace_scope import request_organization
from sdk.utils.helpers import (
    _ROUTABLE_TURING_MODELS,
    _emit_jev_usage,
    _get_api_call_type,
    _promote_routed_turing_api_call_type,
    _reconcile_turing_api_call_type,
    _without_unconfigured_jev_label,
)
from tfc.constants.api_calls import APICallStatusChoices, APICallTypeChoices
from tfc.middleware.workspace_context import get_current_workspace
from tfc.telemetry import wrap_for_thread
from tfc.utils.api_contracts import validated_request
from tfc.utils.base_viewset import no_workspace_q
from tfc.utils.default_on import on_unless_turned_off
from tfc.utils.error_codes import (
    UsageLimitDeclined,
    get_error_for_api_status,
    get_error_message,
    get_usage_error_code,
)
from tfc.utils.evaluation_denials import UsageRefused, record_usage_limit_denial
from tfc.utils.functions import get_eval_stats
from tfc.utils.general_methods import GeneralMethods
from tfc.utils.safe_traceback import sanitized_exception_traceback

logger = structlog.get_logger(__name__)


class EvalUsageRefused(UsageRefused, EvalConfigError):
    """A usage refusal, for callers that catch ``EvalConfigError``."""


_UNSET = object()
_FEEDBACK_WORKSPACE_UNSET = object()
# Stop leaves the metric in one of these. A crashed run leaves ERROR as well.
_STOPPED_METRIC_STATUSES = (StatusType.ERROR.value, StatusType.CANCELLED.value)


def _resolve_column_completion_status(column, dataset):
    """Return ``(column_status, total, passed, error)`` from cells of live rows."""
    from django.db.models import Count, Q

    counts = Cell.objects.filter(
        column=column, dataset=dataset, deleted=False, row__deleted=False
    ).aggregate(
        total=Count("id"),
        passed=Count("id", filter=Q(status=CellStatus.PASS.value)),
        error=Count("id", filter=Q(status=CellStatus.ERROR.value)),
    )
    total = counts["total"] or 0
    passed = counts["passed"] or 0
    error = counts["error"] or 0
    if total > 0 and error == total:
        return StatusType.FAILED.value, total, passed, error
    if total > 0 and error > 0:
        return StatusType.PARTIAL_COMPLETED.value, total, passed, error
    return StatusType.COMPLETED.value, total, passed, error


def _failed_row_reason(error):
    """The reason a failed run records for its cells, never the judge's text.

    An input-too-large refusal and the refusal to grade an error cell keep the
    backend's own text; anything else gets the shared fixed reason.
    """
    # evals.py imports this module, so the helper is imported when it is used.
    from model_hub.views.utils.evals import failed_evaluation_reason

    if isinstance(error, UsageLimitDeclined):
        return str(error)
    refusal = input_too_large_refusal(error)
    if refusal is not None:
        return str(refusal)
    if str(error) == get_error_message("EVALUATION_NOT_FOR_ERROR_CELL"):
        return str(error)
    return failed_evaluation_reason(error)


_RERUN_REASON = "No reasoning available. Please rerun the evaluation."


def _failed_reason_cell_text(error):
    """The text a failed row's reason cell shows.

    A refusal, a mapping that lacks a required input and a judge that can come to
    no result say why; rerunning the same input cannot help, so the cell shows
    that text instead of asking for a rerun. Anything else asks for a rerun.
    """
    from agentic_eval.core.llm.completion_result import ProviderRequestRefusalError
    from agentic_eval.core_evals.fi_utils.exceptions import (
        EvalWithoutResultError,
        MissingRequiredInputError,
    )

    refusal = input_too_large_refusal(error)
    if refusal is not None:
        return str(refusal)
    if isinstance(
        error,
        (
            EvalWithoutResultError,
            MissingRequiredInputError,
            ProviderRequestRefusalError,
        ),
    ):
        return str(error)
    return _RERUN_REASON


def _log_provider_override(template_provider, credential_provider):
    """Note when the saved credentials' provider replaces the template's."""
    if template_provider and template_provider != credential_provider:
        logger.warning(
            "eval_provider_overridden_by_credentials",
            template_provider=template_provider,
            credential_provider=credential_provider,
        )


# Cell reasons for rows the runner cannot score; shown to users as is.
EVAL_NO_MAPPING_REASON = (
    "The evaluation has no input mapping. Map its inputs and run it again."
)
EVAL_NO_RESULT_REASON = "The evaluator returned no result."

# When an HTTP evaluation row runs, auxiliary cells (reason, tags) defer here
# until the winning score cell commits inside the HTTP fence.
_http_result_cells: ContextVar[tuple | None] = ContextVar(
    "http_result_cells", default=None
)


def _managed_judge_settlement(eval_instance, settled_calls):
    """The settlements that paid for this evaluation's judge (summaries
    with their request ids), or None when the judge was not paid with Future
    AGI credits. A managed judge never falls back to another payer, so its
    whole LLM cost was settled by the credit meter."""
    from model_hub.services.model_route import is_managed_route_binding

    managed = is_managed_route_binding(getattr(eval_instance, "model_route", None))
    if not managed and not settled_calls:
        return None
    return [call.summary() for call in settled_calls]


def _workflow_run():
    """The Temporal workflow run this code runs in, or None outside one."""
    try:
        from tfc.logging.temporal import try_activity_info

        info = try_activity_info()
        if info is None:
            return None
        return info.workflow_id, info.workflow_run_id
    except ImportError:
        return None
    except Exception:  # noqa: BLE001 - fail open so step-id lookup never blocks eval billing
        log_unreadable_step()
        return None


try:
    from ee.usage.utils.usage_entries import (
        count_tiktoken_tokens,
        log_and_deduct_cost_for_api_request,
        refund_cost_for_api_call,
    )
except ImportError:
    count_tiktoken_tokens = None
    log_and_deduct_cost_for_api_request = None
    refund_cost_for_api_call = None


def _evaluator_returned_no_result(eval_result):
    """True when an evaluator run produced nothing to score.

    Evaluators wrap their result as BatchRunResult(eval_results=[result]), and
    an evaluator that could not run returns None inside that list. Other
    non-list shapes are left to the formatter as before.
    """
    if eval_result is None:
        return True
    eval_results = getattr(eval_result, "eval_results", None)
    if eval_results is None:
        return True
    if not isinstance(eval_results, (list, tuple)):
        return False
    if not eval_results or any(entry is None for entry in eval_results):
        return True
    first = eval_results[0]
    # Some evaluators nest the result in one more list: [[{...}]].
    return isinstance(first, list) and (not first or first[0] is None)


def _holds_usage_limit_error(value_infos):
    """True when a cell's value_infos holds the usage limiter's error code.

    value_infos is stored either as a dict or as a JSON string of one.
    """
    if isinstance(value_infos, str):
        try:
            value_infos = json.loads(value_infos)
        except ValueError:
            return False
    return (
        isinstance(value_infos, dict)
        and value_infos.get("error_code") == UsageLimitDeclined.error_code
    )


def _request_organization(request):
    return request_organization(request)


def _request_workspace_filter(request, field_name="workspace"):
    workspace = getattr(request, "workspace", None) or get_current_workspace()
    if not workspace:
        # Every workspace for an organization Admin or Owner, else none.
        return no_workspace_q(request)

    if getattr(workspace, "is_default", False):
        return (
            models.Q(**{field_name: workspace})
            | models.Q(
                **{
                    f"{field_name}__is_default": True,
                    f"{field_name}__organization_id": workspace.organization_id,
                }
            )
            | models.Q(**{f"{field_name}__isnull": True})
        )

    return models.Q(**{field_name: workspace})


def _request_dataset_queryset(request):
    organization = _request_organization(request)
    if organization is None:
        return Dataset.objects.none()
    return Dataset.objects.filter(
        _request_workspace_filter(request),
        organization=organization,
        deleted=False,
    )


def _request_eval_template_queryset(request):
    organization = _request_organization(request)
    if organization is None:
        return EvalTemplate.no_workspace_objects.filter(
            deleted=False,
            owner=OwnerChoices.SYSTEM.value,
        )
    return EvalTemplate.no_workspace_objects.filter(deleted=False).filter(
        models.Q(owner=OwnerChoices.SYSTEM.value)
        | (
            models.Q(owner=OwnerChoices.USER.value, organization=organization)
            & _request_workspace_filter(request)
        )
    )


def _mapped_column_ids(config):
    mapping = config.get("mapping") if isinstance(config, dict) else None
    if not isinstance(mapping, dict):
        return set()

    column_ids = set()
    for value in mapping.values():
        if not isinstance(value, str):
            continue
        column_id_or_name, _json_path = _extract_column_id_and_path(value)
        if is_uuid(str(column_id_or_name)):
            column_ids.add(str(column_id_or_name))
    return column_ids


def _format_messages_to_prompt_chain(messages):
    """Format a list of chat messages into a single prompt-chain string.

    Each message is rendered as ``role: content`` and joined by newlines.
    Multipart content lists are flattened to their text parts.
    """
    parts = []
    for msg in messages:
        role = msg.get("role", "unknown")
        content = msg.get("content", "")

        if isinstance(content, list):
            text_parts = [
                part.get("text", "")
                for part in content
                if isinstance(part, dict) and part.get("type") == "text"
            ]
            content = " ".join(text_parts)

        parts.append(f"{role}: {content}")

    return "\n".join(parts)


@transaction.atomic
def bulk_update_or_create_cells(
    rows_list,
    column_id,
    dataset_id,
    new_values,
    user_eval_metric_id=None,
    skip_completed=False,
    preserve_existing_value=False,
):
    """
    Bulk update or create cells matching the filter criteria

    Args:
        rows_list: List of row IDs to filter by
        column_id: Column ID to filter by
        dataset_id: Dataset ID to filter by
        new_values: Dictionary containing values to update/set
        user_eval_metric_id: Optional — when supplied, the write is skipped
            entirely if the user has stopped this eval mid-run. Mirrors the
            guard in EvaluationRunner._create_cell so that late Temporal
            workers can't overwrite the "User stopped evaluation" state
            set by StopUserEvalView.
        skip_completed: When True, existing cells with status=PASS are left
            untouched (missing cells are still created). Callers that reset
            cells before a run or mark whole evals skipped/failed rely on
            overwriting PASS cells, so this must stay opt-in — only error
            paths that should never destroy a completed result set it.
    """
    # Stop guard: matches the _create_cell path in EvaluationRunner.
    if user_eval_metric_id:
        from model_hub.services.experiment_utils import is_user_eval_stopped

        if is_user_eval_stopped(user_eval_metric_id):
            return 0, 0
    # Normalize IDs to UUID for consistent key comparison
    column_id = (
        uuid.UUID(str(column_id)) if not isinstance(column_id, uuid.UUID) else column_id
    )
    dataset_id = (
        uuid.UUID(str(dataset_id))
        if not isinstance(dataset_id, uuid.UUID)
        else dataset_id
    )

    # Get existing cells that match our filters
    existing_cells = Cell.objects.filter(
        row__in=rows_list, column=column_id, dataset=dataset_id
    )

    if new_values.get("status") == CellStatus.RUNNING.value:
        from model_hub.services.agent_engine_groups import settle_before_reset

        settle_before_reset(existing_cells)

    # Create a dictionary mapping (row_id, column_id, dataset_id) -> cell
    existing_dict = {
        (cell.row_id, cell.column_id, cell.dataset_id): cell for cell in existing_cells
    }

    cells_to_update = []
    cells_to_create = []

    # Process each row to determine if update or create is needed
    for row_id in rows_list:
        key = (row_id, column_id, dataset_id)

        if key in existing_dict:
            cell = existing_dict[key]
            if skip_completed and cell.status == CellStatus.PASS.value:
                continue
            preserved = None
            if preserve_existing_value:
                from model_hub.utils.eval_cell_status import (
                    merge_error_value_infos,
                    prior_score_value,
                )

                preserved = prior_score_value(cell)
            for field, value in new_values.items():
                if field == "value" and preserved is not None:
                    cell.value = preserved
                    continue
                if field == "value_infos" and preserved is not None:
                    info_dict = (
                        dict(value)
                        if isinstance(value, dict)
                        else json.loads(value)
                        if isinstance(value, str) and value.strip()
                        else {}
                    )
                    value = merge_error_value_infos(
                        cell.value_infos,
                        info_dict,
                        preserved_value=preserved,
                    )
                setattr(cell, field, value)
            cells_to_update.append(cell)
        else:
            # Create new cell
            new_cell = Cell(
                row_id=row_id, column_id=column_id, dataset_id=dataset_id, **new_values
            )
            cells_to_create.append(new_cell)

    # Perform bulk operations
    if cells_to_update:
        # Get all fields that need updating
        update_fields = list(new_values.keys())
        Cell.objects.bulk_update(cells_to_update, update_fields)

    if cells_to_create:
        Cell.objects.bulk_create(cells_to_create)

    return len(cells_to_update), len(cells_to_create)


def _is_knowledge_base_uuid(uuid_value, dataset):
    """
    Check if a UUID value belongs to a KnowledgeBaseFile.

    Args:
        uuid_value: The value to check (can be string, int, or UUID)

    Returns:
        bool: True if the UUID exists in KnowledgeBaseFile, False otherwise
    """
    if not uuid_value:
        return False

    # Check if it's a valid UUID format
    if not is_uuid(str(uuid_value)):
        return False

    # Check if it exists in KnowledgeBaseFile
    try:
        workspace_scope = models.Q(workspace_id=dataset.workspace_id)
        if dataset.workspace_id is None or dataset.workspace.is_default:
            workspace_scope |= models.Q(workspace__isnull=True) | models.Q(
                workspace__is_default=True,
                workspace__organization_id=dataset.organization_id,
            )
        return KnowledgeBaseFile.no_workspace_objects.filter(
            workspace_scope,
            id=str(uuid_value),
            organization_id=dataset.organization_id,
        ).exists()
    except Exception:
        return False


def _extract_column_id_and_path(value):
    """
    Extract column ID/name and JSON path from a mapping value.

    Handles:
    - Plain column UUIDs: d3f7e8a9-1234-5678-9abc-def012345678
    - UUID with JSON path: d3f7e8a9-1234-5678-9abc-def012345678.nested.path
    - UUID with bracket index: d3f7e8a9-1234-5678-9abc-def012345678[0]
    - Plain column names: input
    - Column names with JSON path: input.year, input.nested.path
    - Column names with bracket index: images[0]

    Returns:
        tuple: (column_id_or_name, json_path) where json_path is None if not present
               For bracket notation, json_path will be the index like "[0]"
    """
    if not value or not isinstance(value, str):
        return value, None

    # Try UUID with bracket index: uuid[0]
    uuid_with_bracket_pattern = (
        r"^([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})(\[\d+\])$"
    )
    match = re.match(uuid_with_bracket_pattern, value, re.IGNORECASE)
    if match:
        return match.group(1), match.group(2)

    # Try UUID pattern first: uuid.json.path
    uuid_with_path_pattern = (
        r"^([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\.(.+)$"
    )
    match = re.match(uuid_with_path_pattern, value, re.IGNORECASE)
    if match:
        return match.group(1), match.group(2)

    # Check if it's a plain UUID (no path)
    plain_uuid_pattern = (
        r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
    )
    if re.match(plain_uuid_pattern, value, re.IGNORECASE):
        return value, None

    # Handle column NAME with bracket index: images[0]
    bracket_match = re.match(r"^(.+?)(\[\d+\])$", value)
    if bracket_match:
        return bracket_match.group(1), bracket_match.group(2)

    # Handle column NAME with optional JSON path: input.year
    if "." in value:
        parts = value.split(".", 1)  # Split on first dot only
        return parts[0], parts[1]  # (column_name, json_path)

    # Plain column name (no path)
    return value, None


def _get_cell_value_with_json_path(cell, json_path):
    """
    Get cell value, applying JSON path if specified.

    Args:
        cell: The Cell object
        json_path: Optional JSON path to extract from the cell value

    Returns:
        The cell value or extracted JSON path value
    """
    if not cell or not cell.value:
        return None

    if not json_path:
        return cell.value

    # Try to parse the cell value as JSON and extract the path
    parsed_json, is_valid = parse_json_safely(cell.value)
    if is_valid:
        return resolve_json_path(parsed_json, json_path)

    # If not valid JSON, return the original value
    return cell.value


def _resolve_column_reference(column_ref, dataset_id):
    """
    Resolve a column reference (UUID or name) to a Column object.

    Args:
        column_ref: Column UUID or column name
        dataset_id: The dataset to search in

    Returns:
        Column object or None if not found
    """
    # Try as UUID first; a name such as "input" goes straight to the name lookup.
    if is_uuid(str(column_ref)):
        try:
            return Column.objects.get(id=column_ref, dataset_id=dataset_id)
        except (Column.DoesNotExist, ValueError, ValidationError):
            pass

    # Try as column name within the dataset
    try:
        return Column.objects.get(name=column_ref, dataset_id=dataset_id)
    except Column.DoesNotExist:
        return None
    except Column.MultipleObjectsReturned:
        logger.warning(
            "Multiple columns named %r in dataset %s; selecting earliest column deterministically",
            column_ref,
            dataset_id,
        )
        return (
            Column.objects.filter(name=column_ref, dataset_id=dataset_id)
            .order_by("created_at", "id")
            .first()
        )


# Special mapping value keys for experiment eval context
_SPECIAL_MAPPING_VALUES = {"output", "prompt_chain"}


def _is_special_mapping_value(value):
    """Check if a mapping value is a special experiment-context reference."""
    return isinstance(value, str) and value.lower() in _SPECIAL_MAPPING_VALUES


def _get_agent_node_messages(eac, column):
    """
    Resolve prompt messages for a specific LLM node in an agent experiment.

    Navigates: EAC -> graph_version -> Node (via column.metadata.node_id)
    -> PromptTemplateNode -> PromptVersion -> prompt_config_snapshot.

    Returns messages (list or dict) from the node's PromptVersion, or None.
    """
    from agent_playground.models.node import Node
    from agent_playground.models.prompt_template_node import PromptTemplateNode

    node_id = None

    # Primary: get node_id from column metadata
    if column and column.metadata and isinstance(column.metadata, dict):
        node_id = column.metadata.get("node_id")

    # Fallback: match by column name suffix against node names
    if not node_id and column:
        try:
            llm_nodes = Node.objects.filter(
                graph_version=eac.graph_version,
                deleted=False,
                node_template__name="llm_prompt",
            )
            for node in llm_nodes:
                if column.name.endswith(f"-{node.name}"):
                    node_id = str(node.id)
                    break
        except Exception as e:
            logger.warning(f"prompt_chain: fallback node name matching failed: {e}")

    if not node_id:
        logger.warning(
            f"prompt_chain: could not determine node_id for column "
            f"{column.id if column else 'None'}"
        )
        return None

    try:
        ptn = PromptTemplateNode.objects.select_related("prompt_version").get(
            node_id=node_id, deleted=False
        )
    except PromptTemplateNode.DoesNotExist:
        logger.warning(f"prompt_chain: no PromptTemplateNode for node {node_id}")
        return None

    prompt_config = ptn.prompt_version.prompt_config_snapshot
    if not prompt_config:
        logger.warning(f"prompt_chain: empty prompt_config_snapshot for node {node_id}")
        return None

    return prompt_config


def _resolve_prompt_chain_from_run_prompter(runner, row):
    """
    Resolve prompt_chain from a RunPrompter's messages for base eval context.

    Uses populate_placeholders to substitute {{column_name}} variables,
    matching the per-EDT prompt_chain format (all roles, "role: content").
    """
    try:
        from model_hub.views.run_prompt import populate_placeholders

        messages = runner.run_prompter.messages
        if not messages:
            logger.warning(
                f"prompt_chain: RunPrompter {runner.run_prompter.id} has no messages"
            )
            return None

        col_id = runner.column.id if runner.column else None
        rp_config = getattr(runner.run_prompter, "run_prompt_config", {}) or {}
        populated_messages = populate_placeholders(
            messages,
            runner.dataset.id,
            row.id,
            col_id,
            model_name="",
            template_format=rp_config.get("template_format"),
            # Rebuilds the prompt text for an eval; nothing is sent from here.
            strict=False,
        )

        return _format_messages_to_prompt_chain(populated_messages)
    except Exception as e:
        logger.error(
            f"Error resolving prompt_chain from RunPrompter "
            f"{getattr(runner.run_prompter, 'id', '?')}, "
            f"row {getattr(row, 'id', '?')}: {e}",
            exc_info=True,
        )
        return None


def _resolve_special_value(value, row, runner):
    """
    Resolve a special mapping value to actual data.

    Works in two contexts:
    1. Per-EDT eval: runner.experiment_dataset is set, runner.column = prompt output column.
    2. Base eval: runner.experiment_dataset is None but runner.column = experiment base column.
       This allows dependent evals to resolve 'output' against the experiment's base column.

    Special values:
    - 'output': Cell value from runner.column (prompt output or base column) for this row.
    - 'prompt_chain': Full prompt text with {{variables}} substituted from row cells.
    """
    if not runner or (
        not runner.experiment_dataset
        and not runner.column
        and not getattr(runner, "base_column", None)
    ):
        return None

    value_lower = value.lower()

    if value_lower == "output":
        # For base evals (no experiment_dataset), use base_column which preserves
        # the actual data column — self.column gets overwritten to the eval result
        # column by load_user_eval_metric when is_only_eval=True.
        if not runner.experiment_dataset and getattr(runner, "base_column", None):
            output_col = runner.base_column
        else:
            output_col = runner.column
        if not output_col:
            return None
        try:
            cell = Cell.objects.get(
                column=output_col,
                row=row,
                deleted=False,
                dataset_id=row.dataset_id,
                column__dataset_id=row.dataset_id,
            )
            _check_prompt_cell(cell)
            if cell.status == CellStatus.ERROR.value:
                raise ValueError(get_error_message("EVALUATION_NOT_FOR_ERROR_CELL"))
            return cell.value
        except Cell.DoesNotExist:
            return None

    elif value_lower == "prompt_chain":
        try:
            if not runner.experiment_dataset:
                # Fallback: resolve from RunPrompter if available
                # (base eval on run_prompt column)
                if getattr(runner, "run_prompter", None):
                    return _resolve_prompt_chain_from_run_prompter(runner, row)
                logger.warning(
                    "prompt_chain: runner.experiment_dataset is None "
                    "and no run_prompter"
                )
                return None
            from model_hub.services.experiment_config_resolver import (
                DEFAULT_EXPERIMENT_TEMPLATE_FORMAT,
                resolve_prompt_config,
                snapshot_template_format,
            )

            # Render the chain the way the experiment run rendered the prompt:
            # same template format, cell values inserted as written.
            epc = getattr(runner.experiment_dataset, "prompt_config", None)
            if epc:
                messages = epc.get_messages()
                # Resolved through the version ownership check.
                tf = resolve_prompt_config(epc)["configuration"].get("template_format")
            else:
                # Check if this is an agent experiment
                eac = getattr(runner.experiment_dataset, "agent_config", None)
                if not eac:
                    logger.warning(
                        f"prompt_chain: no prompt_config or agent_config on EDT "
                        f"{runner.experiment_dataset.id}"
                    )
                    return None
                messages = _get_agent_node_messages(eac, runner.column)
                # The agent runtime renders the node in its saved format, so
                # read it before the snapshot is flattened into messages.
                tf = (
                    snapshot_template_format(messages)
                    or DEFAULT_EXPERIMENT_TEMPLATE_FORMAT
                )

            if not messages:
                logger.warning(
                    f"prompt_chain: could not resolve messages for EDT "
                    f"{runner.experiment_dataset.id}"
                )
                return None

            # Normalize: prompt_config_snapshot can be a wrapper dict
            # e.g. {'messages': [...], 'placeholders': [], 'configuration': {...}}
            if isinstance(messages, dict):
                messages = messages.get("messages", [messages])

            # Use populate_placeholders to resolve {{column_name}} variables,
            # same mechanism used during actual prompt execution.
            from model_hub.views.run_prompt import populate_placeholders

            col_id = runner.column.id if runner.column else None
            populated_messages = populate_placeholders(
                messages,
                runner.dataset.id,
                row.id,
                col_id,
                model_name="",
                template_format=tf,
                # Rebuilds the prompt text for an eval; nothing is sent from here.
                strict=False,
                escape_mustache=False,
            )

            return _format_messages_to_prompt_chain(populated_messages)
        except Exception as e:
            logger.error(
                f"Error resolving prompt_chain for EDT "
                f"{getattr(runner.experiment_dataset, 'id', '?')}, "
                f"row {getattr(row, 'id', '?')}: {e}",
                exc_info=True,
            )
            return None

    return None


def _is_prompt_column(column) -> bool:
    return getattr(column, "source", None) == SourceChoices.RUN_PROMPT.value


PROMPT_INPUT_NOT_READY = (
    "A prompt input failed or has not finished. Run the prompt successfully before "
    "evaluating this row."
)


# What a judge that reads the whole row finds for such a prompt when nothing it has to
# judge is taken from it. The text of the cell is a provider's error, and no answer.
NO_PROMPT_ANSWER = "(no answer: this prompt failed or has not finished)"


def _check_prompt_cell(cell):
    if (
        _is_prompt_column(getattr(cell, "column", None))
        and cell.status != CellStatus.PASS.value
    ):
        raise EvalConfigError(PROMPT_INPUT_NOT_READY)


def whole_row(row, *, is_mapped: bool) -> dict[str, Any]:
    """The inputs of a row by the names of their columns, without earlier evaluations.

    A mapped cell was checked when the mapping was read. Another prompt of the row that
    failed, still runs or never ran is no reason to refuse what stands there: the judge
    reads that it gave no answer. With nothing mapped the row is all there is to judge.
    """
    context = {}
    unready = []
    prompts = dict(
        Column.objects.filter(
            dataset_id=row.dataset_id,
            source=SourceChoices.RUN_PROMPT.value,
            deleted=False,
        ).values_list("id", "name")
    )
    cells = (
        Cell.objects.filter(
            row=row,
            dataset_id=row.dataset_id,
            column__dataset_id=row.dataset_id,
            deleted=False,
            column__deleted=False,
        )
        .exclude(column__source__contains="evaluation")
        .select_related("column")
    )
    for cell in cells:
        prompts.pop(cell.column_id, None)
        value = cell.value
        if _is_prompt_column(cell.column) and cell.status != CellStatus.PASS.value:
            unready.append(cell.column.name)
            continue
        if isinstance(value, str):
            try:
                value = json.loads(value)
            except ValueError:
                pass
        if cell.column.name:
            context[cell.column.name] = value
    # A prompt without a cell has not come to this row yet.
    unready += prompts.values()
    if unready and not is_mapped:
        raise EvalConfigError(PROMPT_INPUT_NOT_READY)
    context |= dict.fromkeys(filter(None, unready), NO_PROMPT_ANSWER)
    if not context:
        raise EvalConfigError("This row has no inputs to evaluate.")
    return context


def prepare_dataset_inputs(
    row,
    inputs,
    template_config,
    binding_config,
    *,
    template,
    evaluator,
    organization_id,
):
    """Use the same stored evidence for a grid row and its preview."""
    from model_hub.services.eval_criteria_prompt import bind_mapped_context

    config = template_config if isinstance(template_config, dict) else {}
    if reads_full_row(config, binding_config):
        inputs["row_context"] = whole_row(
            row,
            is_mapped=any(
                was_given(inputs, key) for key in inputs.get("required_keys") or ()
            ),
        )
    if getattr(template, "eval_type", "") == "code":
        from evaluations.engine.preprocessing import preprocess_inputs

        inputs = preprocess_inputs(
            getattr(template, "name", ""),
            inputs,
            evaluator=evaluator,
            organization_id=organization_id,
        )
    bind_mapped_context(config, inputs)
    return inputs


def process_mapping(
    mappings,
    row,
    replace_column_id=None,
    column_id=None,
    run_prompt_column=False,
    runner=None,
    eval_template_name=None,
):
    required_field = []
    mapping = []

    # Collect all column IDs that need to be fetched (extracting base column IDs from JSON paths)
    # Skip special mapping values — they resolve via runner context, not column lookup
    column_ids_to_fetch = set()
    for key, value in mappings.items():
        if key == "call_type":
            continue
        if isinstance(value, list):
            for item in value:
                if _is_special_mapping_value(item):
                    continue
                data = item if str(item) != str(replace_column_id) else column_id
                if data and not _is_knowledge_base_uuid(data, row.dataset):
                    base_col_id, _ = _extract_column_id_and_path(str(data))
                    column_ids_to_fetch.add(str(base_col_id))
        else:
            if _is_special_mapping_value(value):
                continue
            data = value if str(value) != str(replace_column_id) else column_id
            if data and not _is_knowledge_base_uuid(data, row.dataset):
                base_col_id, _ = _extract_column_id_and_path(str(data))
                column_ids_to_fetch.add(str(base_col_id))

    # Batch fetch all cells in a single query
    cells_by_column = {}
    if column_ids_to_fetch:
        cells = Cell.objects.filter(
            column__id__in=column_ids_to_fetch,
            row=row,
            column__dataset_id=row.dataset_id,
            dataset_id=row.dataset_id,
        ).select_related("column")
        for found in cells:
            _check_prompt_cell(found)
            cells_by_column[str(found.column_id)] = found

    for key, value in mappings.items():
        if key == "call_type":
            required_field.append(key)
            mapping.append(value)
            continue
        if isinstance(value, list):
            data_list = []
            # Process each item in the list
            for item in value:
                # Check for special mapping values (output, prompt_chain)
                if _is_special_mapping_value(item):
                    resolved = _resolve_special_value(item, row, runner)
                    data_list.append(resolved)
                    continue

                data = item if str(item) != str(replace_column_id) else column_id
                try:
                    if data:
                        # Check if it's a KnowledgeBaseFile UUID
                        if _is_knowledge_base_uuid(data, row.dataset):
                            # Pass through UUID unchanged
                            data_list.append(str(data))
                        else:
                            # Treat as column ID and fetch cell value
                            # Extract column ID and JSON path
                            base_col_id, json_path = _extract_column_id_and_path(
                                str(data)
                            )
                            cell = cells_by_column.get(str(base_col_id))
                            if cell:
                                if cell.status == CellStatus.ERROR.value:
                                    raise ValueError(
                                        get_error_message(
                                            "EVALUATION_NOT_FOR_ERROR_CELL"
                                        )
                                    )
                                # Apply JSON path resolution if needed
                                cell_value = _get_cell_value_with_json_path(
                                    cell, json_path
                                )
                                data_list.append(cell_value)
                            else:
                                data_list.append(None)
                    else:
                        data_list.append(None)
                except Exception as e:
                    if str(e) == get_error_message("EVALUATION_NOT_FOR_ERROR_CELL"):
                        raise ValueError(  # noqa: B904
                            get_error_message("EVALUATION_NOT_FOR_ERROR_CELL")
                        )
                    data_list.append(None)
            mapping.append(data_list)
            required_field.append(key)
        else:
            # Check for special mapping values (output, prompt_chain)
            if _is_special_mapping_value(value):
                resolved = _resolve_special_value(value, row, runner)
                mapping.append(resolved)
                required_field.append(key)
                continue

            data = value if str(value) != str(replace_column_id) else column_id

            # For prompt_instruction_adherence: resolve "prompt" key to RunPrompter messages dict
            if (
                eval_template_name == "prompt_instruction_adherence"
                and key == "prompt"
                and data
                and not _is_knowledge_base_uuid(data, row.dataset)
            ):
                try:
                    base_col_id, _ = _extract_column_id_and_path(str(data))
                    prompt_column = Column.objects.get(
                        id=base_col_id, dataset_id=row.dataset_id
                    )
                    run_prompter = RunPrompter.objects.get(
                        id=prompt_column.source_id, dataset_id=row.dataset_id
                    )

                    system_messages = [
                        msg
                        for msg in run_prompter.messages
                        if msg.get("role") == "system"
                    ]
                    user_messages = [
                        msg
                        for msg in run_prompter.messages
                        if msg.get("role") == "user"
                    ]

                    prompt_dict = {
                        "system_prompt": system_messages,
                        "user_prompt": user_messages,
                    }
                    mapping.append(prompt_dict)
                    required_field.append(key)
                    continue  # Skip normal cell resolution for this key
                except (Column.DoesNotExist, RunPrompter.DoesNotExist):
                    pass  # Fall through to normal cell resolution below

            try:
                if data:
                    # Check if it's a KnowledgeBaseFile UUID
                    if _is_knowledge_base_uuid(data, row.dataset):
                        # Pass through UUID unchanged
                        mapping.append(str(data))
                        required_field.append(key)
                    else:
                        # Treat as column ID and fetch cell value
                        # Extract column ID and JSON path
                        base_col_id, json_path = _extract_column_id_and_path(str(data))
                        cell = cells_by_column.get(str(base_col_id))
                        if cell:
                            if cell.status == CellStatus.ERROR.value:
                                raise ValueError(
                                    get_error_message("EVALUATION_NOT_FOR_ERROR_CELL")
                                )
                            # Apply JSON path resolution if needed
                            cell_value = _get_cell_value_with_json_path(cell, json_path)
                            mapping.append(cell_value)
                            required_field.append(key)
            except Exception as e:
                if str(e) == get_error_message("EVALUATION_NOT_FOR_ERROR_CELL"):
                    raise ValueError(
                        get_error_message("EVALUATION_NOT_FOR_ERROR_CELL")
                    ) from e
                logger.error(f"{e} e*****")

            if run_prompt_column:
                if key == "output" and not mappings.get("input"):
                    # Skip if value is a KnowledgeBaseFile UUID
                    if not _is_knowledge_base_uuid(value, row.dataset):
                        try:
                            output_column = Column.objects.get(
                                id=value, dataset_id=row.dataset_id
                            )
                            prompt_column = RunPrompter.objects.get(
                                id=output_column.source_id, dataset_id=row.dataset_id
                            )
                            # Get the user prompt from messages
                            prompt = "\n".join(
                                [
                                    runner._replace_dynamic_ids(content["text"], row)
                                    for message in prompt_column.messages
                                    if message["role"] == "user"
                                    for content in message["content"]
                                    if content["type"] == "text"
                                ]
                            )
                            mapping.insert(0, prompt)
                            required_field.insert(0, "input")
                        except (Column.DoesNotExist, RunPrompter.DoesNotExist):
                            pass
    return required_field, mapping


def mapped_columns(mappings, dataset_id) -> list[str]:
    """The inputs among ``mappings``, all without a cell in a row, that are mapped to a
    column of the dataset. They are empty, and not forgotten. But a prompt that has no
    cell there never ran for this row, and what it did not say cannot be judged."""
    found = []
    for key, value in (mappings or {}).items():
        if not value or not isinstance(value, str):
            continue
        reference, _ = _extract_column_id_and_path(value)
        column = _resolve_column_reference(reference, dataset_id)
        if _is_prompt_column(column):
            raise EvalConfigError(PROMPT_INPUT_NOT_READY)
        if column:
            found.append(key)
    return found


class FewShotExamples(list):
    """Few-shot content blocks, with how many feedback examples they hold.

    An example's label block cannot be told apart, by its text, from an input
    that starts the same way, so the code that asks for the examples says how
    many it got. A copy that loses this attribute (serialised, or built
    elsewhere) leaves the reader to count the blocks itself.
    """

    def __init__(self, blocks=(), example_count: int = 0):
        super().__init__(blocks)
        self.example_count = example_count


def _is_skipped_eval_result(result_data) -> bool:
    from evaluations.result_status import is_skipped

    return isinstance(result_data, dict) and is_skipped(result_data.get("metadata"))


def _metadata_dict(raw: Any) -> dict[str, Any]:
    """Evaluator metadata as a dict the preview can add its own keys to.

    Evaluators return a dict, a JSON-encoded dict (the LLM judges) or nothing.
    Any other value is kept as it is under ``raw``.
    """
    value = raw
    if isinstance(raw, str):
        try:
            value = json.loads(raw)
        except ValueError:
            value = None
    if isinstance(value, dict):
        return value
    return {"raw": raw} if raw else {}


class EvaluationRunner:
    # Few-shot examples from past feedback join the evaluator's message. A caller
    # that measures that message before sending turns them off.
    examples_from_feedback = True
    # The evaluation of a dataset that this run belongs to, if any.
    user_eval_metric_id: Any = None
    actor_user_id: str | uuid.UUID | None = None
    # The scheduled activity that evaluates the rows, and the column that gets the
    # results. The rows run in threads that do not see the activity, so whoever
    # starts them sets it. Without it a cell's usage event has no id of its own.
    usage_scope: tuple[str, str] | None = None
    usage_column_id: str | uuid.UUID = ""
    # Set once this run has seen that its evaluation was stopped.
    _stop_seen: bool = False

    def __init__(
        self,
        user_eval_metric_id,
        experiment_dataset=None,
        column=None,
        optimize=None,
        is_only_eval=False,
        format_output=False,
        cancel_event=None,
        futureagi_eval=False,
        protect=False,
        protect_flash=False,
        source=None,
        source_id=None,
        source_configs=None,
        sdk_uuid=None,
        organization_id=None,
        workspace_id=None,
        version_number=None,
        feedback_workspace_id=_FEEDBACK_WORKSPACE_UNSET,
        update_metric_status=True,
        use_working_copy=False,
        log_version_lookup_failure=True,
        actor_user_id=None,
    ):
        if use_working_copy and version_number is not None:
            raise ValueError(
                "Cannot specify version_number when use_working_copy=True."
            )
        self.user_eval_metric_id = user_eval_metric_id
        self.column = column
        self.user_eval_metric = None
        self.experiment_dataset = experiment_dataset
        self.run_prompter = None  # Set for base eval on run_prompt columns
        self.base_column = None  # Base column for "output" resolution in base evals
        self.eval_template = None
        self.eval_class = None
        self.eval_instance = None
        self.optimize = optimize
        self.replace_column_id = None
        self.is_only_eval = is_only_eval
        self.criteria = None
        self.dataset = None
        self.input_cols = None
        self.table_name = None
        self.input_types = None
        self.num_tables = None
        self.cancel_event = cancel_event
        self.futureagi_eval = futureagi_eval
        self.dataset_feedback_groups = {}
        self._optimizer_feedback_scope: tuple | None = None
        self._optimizer_feedback_ids: list[str] = []
        self.df = None
        self.protect = protect
        self.protect_flash = protect_flash
        self.format_output_flag = format_output
        self.source = source
        self.source_id = str(source_id) if source_id else None
        self.source_configs = {} if source_configs is None else source_configs
        self.organization_id = organization_id
        self.workspace_id = workspace_id
        # Keep admitted run scope separate from template-derived display context.
        # feedback_workspace_id binds feedback only; workspace_id still selects
        # provider keys and knowledge bases.
        self._feedback_run_scope = (
            organization_id,
            workspace_id
            if feedback_workspace_id is _FEEDBACK_WORKSPACE_UNSET
            else feedback_workspace_id,
        )
        self.actor_user_id = actor_user_id
        self.version_number = version_number
        self.use_working_copy = bool(use_working_copy)
        self.log_version_lookup_failure = log_version_lookup_failure
        self._resolved_version = None
        # Memoized effective config (template_config + snapshot overlay).
        # Populated on first _get_effective_eval_config() call and reused
        # for the rest of the run since neither eval_template nor the
        # resolved version change per row. Invalidated in map_fields when
        # a caller passes an explicit `eval_template` arg.
        self._effective_config_cache: dict | None = None
        self._effective_config_cache_key: tuple | None = None
        if not format_output:
            self._initialize_eval_metric(update_status=update_metric_status)

    def _feedback_examples(self, mapping, required_field=None):
        if not self.examples_from_feedback:
            return []
        return self.get_few_shot_examples(mapping, required_field)

    def get_few_shot_examples(self, mapping, required_field=None):
        """
        Get few-shot examples from existing feedback for an eval template using RAG

        Args:
            eval_template_id: ID of the EvalTemplate

        Returns:
            List of processed few-shot examples
        """
        if self.eval_template is None:
            return []
        # Dataset runs use the persisted metric/dataset binding, not ambient
        # workspace context or the (possibly SYSTEM-owned) eval template.
        run_organization_id, run_workspace_id = getattr(
            self, "_feedback_run_scope", (None, None)
        )
        organization_id = run_organization_id
        workspace_id = run_workspace_id
        metric = self.user_eval_metric
        if metric is None and self._names_a_metric():
            logger.warning("feedback_retrieval_missing_metric_binding")
            return []
        if metric is not None:
            organization_id = getattr(metric, "organization_id", None)
            dataset = getattr(metric, "dataset", None)
            dataset_workspace_id = getattr(dataset, "workspace_id", None)
            same_org = bool(organization_id) and str(
                getattr(dataset, "organization_id", None)
            ) == str(organization_id)
            # A metric run is scheduled: its stored metric workspace, else the
            # organization's default workspace. A dataset with no workspace is
            # bound only to the default workspace; ambient context and run
            # input never choose the workspace.
            workspace_id = (
                feedback_workspace_for_run(
                    organization_id,
                    dataset_workspace_id,
                    started_by=STARTED_BY_SCHEDULE,
                    workspace_id=getattr(metric, "workspace_id", None),
                )
                if same_org
                else None
            )
            if (
                not same_org
                or not workspace_id
                or (
                    self.dataset is not None
                    and (
                        str(self.dataset.organization_id) != str(organization_id)
                        or str(self.dataset.workspace_id) != str(dataset_workspace_id)
                    )
                )
                or (
                    run_organization_id
                    and str(run_organization_id) != str(organization_id)
                )
                or (run_workspace_id and str(run_workspace_id) != str(workspace_id))
                or (
                    self.user_eval_metric_id
                    and str(getattr(metric, "id", None))
                    != str(self.user_eval_metric_id)
                )
                or (
                    self.organization_id
                    and str(self.organization_id) != str(organization_id)
                )
                or (self.workspace_id and str(self.workspace_id) != str(workspace_id))
            ):
                logger.warning("feedback_retrieval_invalid_metric_binding")
                return []
        feedback_ids: list[str] | None = None
        dataset = None
        if self.optimize is not None:
            from model_hub.utils.optimization_scope import optimization_feedback_ids

            dataset = self.optimize.dataset
            scope = (
                dataset.id,
                dataset.organization_id,
                dataset.workspace_id,
                dataset.deleted,
                self.eval_template.id,
            )
            # One eligibility snapshot per runner. Feedback recalculation creates
            # a new runner, so submitted corrections are included immediately.
            if self._optimizer_feedback_scope != scope:
                self._optimizer_feedback_ids = optimization_feedback_ids(
                    dataset, self.eval_template.id
                )
                self._optimizer_feedback_scope = scope
            feedback_ids = self._optimizer_feedback_ids
            if not feedback_ids:
                frozen = self._frozen_few_shots(
                    [], [], dataset.organization_id, None, []
                )
                return [] if frozen is None else frozen
            organization_id = dataset.organization_id
            # Eligible IDs include legacy default-workspace records. Private
            # workspaces also retain the exact vector workspace predicate.
            if dataset.workspace_id and not dataset.workspace.is_default:
                workspace_id = dataset.workspace_id
            else:
                workspace_id = None
        frozen = self._frozen_few_shots(
            mapping, required_field, organization_id, workspace_id, feedback_ids
        )
        if frozen is not None:
            return frozen
        all_examples = FewShotExamples()
        if not organization_id:
            logger.warning(
                "No organization_id available for filtering in get_few_shot_examples - returning empty examples"
            )
            return all_examples
        if feedback_ids is None and not workspace_id:
            logger.warning("feedback_retrieval_missing_workspace")
            return all_examples

        embedding_manager = None
        shown: list[Any] = []
        try:
            embedding_manager = EmbeddingManager()
            if feedback_ids is not None:
                from model_hub.utils.optimization_feedback import (
                    DatasetFeedbackVectorDB,
                )

                # Searches return only vectors of this dataset's eligible feedback.
                embedding_manager.db_client.close()
                embedding_manager.db_client = DatasetFeedbackVectorDB(feedback_ids)

            start_time = datetime.now()
            examples = embedding_manager.retrieve_avg_rag_based_examples(
                eval_id=self.eval_template.id,
                inputs=mapping,
                input_cols=required_field,
                organization_id=organization_id,
                workspace_id=workspace_id,
            )
            end_time = datetime.now()
            elapsed_time = (end_time - start_time).total_seconds()
            logger.info(
                f"retrieve_avg_rag_based_examples query took {elapsed_time:.2f} seconds to execute"
            )
            start_time = datetime.now()

            # Process examples into few-shot format
            from agentic_eval.core.embeddings.feedback_image_guard import (
                process_feedback_examples_safely,
            )

            dataset_few_shots = process_feedback_examples_safely(
                embedding_manager,
                examples,
                inputs=required_field,
                feedback_col_name="feedback_comment",
                corrected_label_col_name="feedback_value",
                organization_id=organization_id,
                dataset_id=getattr(dataset, "id", None),
            )
            end_time = datetime.now()
            elapsed_time = (end_time - start_time).total_seconds()
            logger.info(
                f"process_examples query took {elapsed_time:.2f} seconds to execute"
            )
            all_examples.extend(dataset_few_shots)
            # process_examples writes one labelled example per one it is given,
            # so the retrieved examples are the count (it can be high only when
            # formatting fails part-way, which process_examples logs).
            if dataset_few_shots:
                shown = examples or []
                all_examples.example_count += len(shown)

        except Exception as e:
            logger.warning(
                "eval_runner_feedback_dataset_error",
                error_type=type(e).__name__,
                error=str(e),
            )

        finally:
            if embedding_manager is not None:
                # Retrieval owns the vector client, not the caller's Django
                # connections (which may be inside a request transaction).
                try:
                    embedding_manager.close()
                except Exception:
                    logger.exception("Error closing feedback vector client")
        if self._may_be_a_v2_judge(organization_id):
            from model_hub.services.eval_calibration import live_few_shots

            return live_few_shots(all_examples, shown, organization_id)
        return all_examples

    def _names_a_metric(self) -> bool:
        """Whether this runner was made for the evaluation of a dataset. The
        playground, the dataset preview and evals on other platforms have none: they
        give the evaluator's type in its place."""
        try:
            uuid.UUID(str(self.user_eval_metric_id))
        except ValueError:
            return False
        return True

    def _may_be_a_v2_judge(self, organization_id) -> bool:
        """The setting is asked first: with it off, nothing here reads the template."""
        if not organization_id or not v2_is_on(organization_id):
            return False
        # The version that runs decides, as for the evaluator class: a pinned
        # version can be of another type than the template is today.
        eval_type_id = self._get_effective_eval_config().get("eval_type_id")
        return bool(eval_type_id == AGENT_EVALUATOR_TYPE_ID)

    def _frozen_few_shots(
        self, mapping, required_field, organization_id, workspace_id, feedback_ids
    ):
        """What a v2 agent judge gets instead of the live search, else None. With the
        setting off the frozen search is not even loaded."""
        if not self._may_be_a_v2_judge(organization_id):
            return None
        from model_hub.services.eval_calibration import frozen_few_shots

        assert self.eval_template is not None
        return frozen_few_shots(
            eval_template_id=self.eval_template.id,
            organization_id=organization_id,
            workspace_id=workspace_id,
            inputs=list(mapping or []),
            input_cols=list(required_field or []),
            only=feedback_ids,
            workspace_required=feedback_ids is None,
            dataset_id=(
                self.optimize.dataset_id if self.optimize is not None else None
            ),
        )

    def _preview_diagnostics(self, log, value, response, mappings):
        """Overridden by NativeEvaluationRunner for write-free preview diagnostics."""

    def _initialize_eval_metric(self, *, update_status=True):
        """Load metric metadata; batch row runners leave status to their task."""
        from evaluations.engine.version_switch import (
            build_from_version_enabled,
            resolve_version_for_tracking,
        )

        metric_qs = UserEvalMetric.objects.all()
        if build_from_version_enabled():
            metric_qs = metric_qs.select_related("pinned_version")
        self.user_eval_metric = metric_qs.get(id=self.user_eval_metric_id)
        self.dataset = self.user_eval_metric.dataset

        if not self.organization_id and self.dataset:
            self.organization_id = self.dataset.organization.id
            self.workspace_id = (
                self.dataset.workspace.id if self.dataset.workspace else None
            )

        if not self.use_working_copy and self.version_number is None:
            # Resolve the version that will actually run (pinned wins, else
            # template default) so run records and usage logs agree.
            self._resolved_version = resolve_version_for_tracking(
                lambda: EvalTemplateVersion.objects.resolve_for_metric(
                    self.user_eval_metric
                ),
                path="views.eval_runner.EvaluationRunner._initialize_eval_metric",
                pinned=bool(self.user_eval_metric.pinned_version_id),
                log_failure=self.log_version_lookup_failure,
                metric_id=str(self.user_eval_metric_id),
            )
            if (
                self._resolved_version
                and self.source_configs.get("http_context") is not None
                and self.dataset.workspace_id is not None
            ):
                from model_hub.services.recorded_evaluators import (
                    is_definition,
                    recorded_version,
                )

                # An endpoint run is recorded under what it was admitted with:
                # never another workspace's version, but the own definition.
                if is_definition(
                    recorded_version(
                        self.user_eval_metric,
                        self.dataset.organization_id,
                        self.dataset.workspace_id,
                    )
                ):
                    self._resolved_version = None
            if self._resolved_version:
                self.version_number = self._resolved_version.version_number

        if update_status:
            self._mark_metric_running()

    def _mark_metric_running(self):
        """Set the metric RUNNING, unless the user stopped it while it was queued."""
        running = StatusType.RUNNING.value
        not_stopped = (
            (~models.Q(status__in=_STOPPED_METRIC_STATUSES),)
            if self._is_dataset_run()
            else ()
        )
        updated = UserEvalMetric.objects.filter(
            *not_stopped, id=self.user_eval_metric_id
        ).update(status=running)
        if updated == 0 and not_stopped:
            if self._user_requested_stop():
                # Not raised: the task would retry it. run_prompt returns early.
                self._stop_seen = True
                return
            # A crashed run leaves ERROR too, and its retry has to run.
            UserEvalMetric.objects.filter(id=self.user_eval_metric_id).update(
                status=running
            )
        self.user_eval_metric.status = running

    def _is_dataset_run(self):
        """True unless this evaluates an experiment's or an optimisation's columns.

        Those runs have their own stop handling and completion rules.
        """
        source_configs = getattr(self, "source_configs", None) or {}
        return not (
            source_configs.get("experiment_id")
            or getattr(self, "experiment_dataset", None)
            or getattr(self, "optimize", None)
            or getattr(self, "source", None) in ("experiment", "optimization")
        )

    def _user_requested_stop(self):
        """True when the metric is stopped now and it was the user who stopped it.

        A crashed run leaves the same ERROR status, so the status alone does not
        tell a Stop from a run that is about to be retried. The reason matters:
        a new run also asks the previous one to cancel.
        """
        from model_hub.services.experiment_utils import is_user_eval_stopped

        metric_id = getattr(self, "user_eval_metric_id", None)
        if metric_id is None:
            return False
        if not self._is_dataset_run() or not is_user_eval_stopped(metric_id):
            return False
        try:
            from tfc.utils.distributed_state import evaluation_tracker

            cancel_request = evaluation_tracker.get_cancel_request(metric_id)
        except Exception as e:  # noqa: BLE001 - unknown means run, so no retry is lost
            logger.warning(
                "evaluation_stop_request_unreadable",
                eval_id=str(metric_id),
                error_type=type(e).__name__,
            )
            return False
        return (
            isinstance(cancel_request, dict)
            and cancel_request.get("reason") == "user_stopped"
        )

    def _run_stopped(self):
        """True once this dataset run's evaluation was stopped or deleted.

        The same check makes _create_cell drop a result, so a row that starts now
        would be paid for and thrown away. It stays True for this runner: a rerun
        that sets the metric RUNNING again does not revive the stopped run.
        """
        if self._stop_seen:
            return True
        if not self._is_dataset_run():
            return False
        from model_hub.services.experiment_utils import is_user_eval_stopped

        if not is_user_eval_stopped(getattr(self, "user_eval_metric_id", None)):
            return False
        self._stop_seen = True
        logger.info("evaluation_run_stopped", eval_id=str(self.user_eval_metric_id))
        # Stop marks the cells that are RUNNING at that moment. This run may have
        # set some RUNNING just after it.
        from model_hub.utils.eval_cell_status import mark_eval_cells_stopped

        mark_eval_cells_stopped(self.user_eval_metric, reason="Evaluation stopped")
        return True

    def _write_final_status(self, final_status):
        """Write the run's end status, unless a status that must stay is there.

        A racing COMPLETED never replaces FAILED, and a dataset run never replaces
        the status that Stop wrote. The condition is part of the UPDATE, so a Stop
        that lands just before it still wins.
        """
        kept = (
            [StatusType.FAILED.value]
            if final_status == StatusType.COMPLETED.value
            else []
        )
        if self._is_dataset_run():
            kept.extend(_STOPPED_METRIC_STATUSES)
        filter_args = (~models.Q(status__in=kept),) if kept else ()
        updated = UserEvalMetric.objects.filter(
            *filter_args, id=self.user_eval_metric_id
        ).update(status=final_status)
        if updated is None or updated:
            self.user_eval_metric.status = final_status

    def _prepare_template(self, template):
        """Return an unsaveable versioned template copy when the rollout switch is on."""
        if template is None:
            return None
        from evaluations.engine import instance as eval_instance_module
        from evaluations.engine.version_switch import build_from_version_enabled
        from model_hub.services.eval_template_as_of import (
            is_template_version_copy,
            template_as_of_version,
            validate_pinned_version_template,
        )

        use_working_copy = bool(getattr(self, "use_working_copy", False))
        if is_template_version_copy(template):
            return template
        if not build_from_version_enabled() or use_working_copy:
            return self._pinned_http_template(template)

        resolved_version = getattr(self, "_resolved_version", None)
        template_pk = getattr(template, "pk", None)
        validate_pinned_version_template(resolved_version, template_pk)
        if resolved_version is None:
            version_number = getattr(self, "version_number", None)
            metric = getattr(self, "user_eval_metric", None)
            if version_number is not None:
                org_id = getattr(self, "organization_id", None)
                if org_id:
                    from accounts.models.organization import Organization

                    org = Organization.objects.filter(id=org_id).first()
                else:
                    org = getattr(template, "organization", None)
                resolved_version = eval_instance_module.resolve_version(
                    template, version_number=version_number, organization=org
                )
                self.version_number = (
                    resolved_version.version_number if resolved_version else None
                )
            elif (
                metric is not None
                and getattr(metric, "template_id", None) == template_pk
            ):
                resolved_version = EvalTemplateVersion.objects.resolve_for_metric(
                    metric
                )
                validate_pinned_version_template(resolved_version, template_pk)
                if resolved_version:
                    self.version_number = resolved_version.version_number
            else:
                org_id = getattr(self, "organization_id", None)
                if org_id:
                    from accounts.models.organization import Organization

                    org = Organization.objects.filter(id=org_id).first()
                else:
                    org = getattr(template, "organization", None)
                resolved_version = eval_instance_module.resolve_version(
                    template, version_number=None, organization=org
                )
            self._resolved_version = resolved_version

        return template_as_of_version(template, resolved_version)

    def _pinned_http_template(self, template):
        """An endpoint run records its evaluator's live pin: that version runs."""
        version = getattr(self, "_resolved_version", None)
        metric = getattr(self, "user_eval_metric", None)
        if (
            (getattr(self, "source_configs", None) or {}).get("http_context") is None
            or version is None
            or version.id != getattr(metric, "pinned_version_id", None)
            or version.eval_template_id != template.pk
        ):
            return template
        from evaluations.engine.instance import with_version_config

        return with_version_config(template, version)

    def _runs_version(self, version):
        """Whether ``version`` is the version this run runs.

        It is the version the run is told to run (``version_number``: a live
        pin's, or the caller's), else the metric's live pin. A version that is
        only resolved to stamp the run (the template default of an unpinned
        metric) is not run: that metric runs the template row's current
        definition.
        """
        if version is None or getattr(version, "deleted", False):
            return False
        if self.version_number is not None:
            return version.version_number == self.version_number
        metric = getattr(self, "user_eval_metric", None)
        pinned_id = getattr(metric, "pinned_version_id", None)
        return pinned_id is not None and version.id == pinned_id

    def _get_effective_eval_config(self):
        """Return template config with the resolved version applied."""
        from evaluations.engine.version_switch import build_from_version_enabled

        use_working_copy = bool(getattr(self, "use_working_copy", False))
        if build_from_version_enabled():
            template = getattr(self, "eval_template", None)
            if template is not None and not use_working_copy:
                template = self._prepare_template(template)
                self.eval_template = template
            template_config = getattr(template, "config", None) or {}
            return dict(template_config) if isinstance(template_config, dict) else {}

        cache_key = (
            id(getattr(self, "eval_template", None)),
            id(getattr(self, "_resolved_version", None)),
            use_working_copy,
        )
        cached = getattr(self, "_effective_config_cache", None)
        if (
            cached is not None
            and getattr(self, "_effective_config_cache_key", None) == cache_key
        ):
            return cached

        template_config = getattr(self.eval_template, "config", None) or {}
        effective_config = (
            dict(template_config) if isinstance(template_config, dict) else {}
        )

        if use_working_copy:
            self._effective_config_cache_key = cache_key
            self._effective_config_cache = effective_config
            return effective_config

        resolved_version = getattr(self, "_resolved_version", None)
        if resolved_version is None:
            metric = getattr(self, "user_eval_metric", None)
            try:
                if (
                    getattr(self, "version_number", None) is not None
                    and getattr(self, "eval_template", None) is not None
                ):
                    resolved_version = EvalTemplateVersion.objects.filter(
                        eval_template=self.eval_template,
                        version_number=self.version_number,
                        deleted=False,
                    ).first()
                    self._resolved_version = resolved_version
                if resolved_version is None and metric:
                    resolved_version = getattr(metric, "pinned_version", None)
            except DjangoDbError:
                # A pinned metric must not run without its pin.
                pinned = bool(getattr(metric, "pinned_version_id", None))
                logger.warning(
                    (
                        "effective_config_pinned_version_unreadable"
                        if pinned
                        else "effective_config_version_resolution_failed"
                    ),
                    path="eval_runner",
                    eval_template_id=str(getattr(self.eval_template, "id", "")),
                    version_number=getattr(self, "version_number", None),
                    exc_info=True,
                )
                if pinned:
                    raise

        snapshot = getattr(resolved_version, "config_snapshot", None)
        if isinstance(snapshot, dict):
            effective_config.update(snapshot)

        # Refresh the cache key in case _resolved_version got populated above.
        self._effective_config_cache_key = (
            id(getattr(self, "eval_template", None)),
            id(getattr(self, "_resolved_version", None)),
            use_working_copy,
        )
        self._effective_config_cache = effective_config
        return effective_config

    def _saved_choice_version(self):
        """The pinned version whose saved choices run, or None for live choices."""
        if not on_unless_turned_off("EVAL_PINNED_VERSION_SAVED_CHOICES_ENABLED"):
            return None
        metric = getattr(self, "user_eval_metric", None)
        pinned_id = getattr(metric, "pinned_version_id", None)
        if pinned_id is None:
            return None
        self._get_effective_eval_config()
        version = getattr(self, "_resolved_version", None)
        if (
            version is not None
            and version.id == pinned_id
            and not getattr(version, "deleted", False)
        ):
            return version
        return None

    def _get_column_config(self, dataset):
        """Get column configuration based on eval type"""
        logger.info(
            " ----- INSIDE EvaluationRunner : function _get_column_config -----"
        )
        output_type = infer_eval_result_column_data_type(self.eval_template)

        source = SourceChoices.EVALUATION.value
        source_id = self.user_eval_metric_id
        name = self.user_eval_metric.name

        if self.experiment_dataset:
            source = SourceChoices.EXPERIMENT_EVALUATION.value
            source_id = f"{self.experiment_dataset.id}-{self.column.id}-sourceid-{self.user_eval_metric_id}"
            name = f"{self.user_eval_metric.name}-{self.column.name}"
        elif self.optimize:
            source = SourceChoices.OPTIMISATION_EVALUATION.value
            source_id = f"{self.optimize.id}-sourceid-{self.user_eval_metric_id}"
            name = f"{self.user_eval_metric.name}-{self.column.name}"

        return {
            "name": name,
            "data_type": output_type,
            "source": source,
            "source_id": source_id,
            "dataset": dataset,
        }

    def _create_or_update_column(self, dataset, column_config, new_column=False):
        """Create new column or update existing one"""

        if self.is_only_eval and self.replace_column_id and not new_column:
            # Preserve existing cell values and value_infos across a full re-run
            # so prior scores survive if re-evaluation fails mid-run. Only rows
            # that are evaluated: a deleted row's cell would stay Running.
            from model_hub.utils.eval_cell_status import start_eval_rerun

            start_eval_rerun(
                Cell.objects.filter(
                    column__id=self.replace_column_id, deleted=False, row__deleted=False
                )
            )
            return Column.objects.get(id=self.replace_column_id)

        # Use select_for_update to prevent race conditions when multiple async tasks
        # try to create the same column simultaneously
        with transaction.atomic():
            # Lock the dataset to serialize column creation
            dataset_obj = Dataset.no_workspace_objects.select_for_update().get(
                id=dataset.id
            )

            # HTTP source labels can change without replacing their output IDs.
            # Keep non-HTTP evaluation column behavior unchanged.
            http_source = (
                getattr(self.experiment_dataset, "legacy_prompt_config", None) or {}
            ).get("target_type") == "http"
            lookup = column_config
            if http_source:
                if column_config["source"] == SourceChoices.EVALUATION_REASON.value:
                    from model_hub.services.http_reason_columns import (
                        resolve_http_reason_twins,
                    )

                    metric_name = (
                        self.user_eval_metric.name
                        if self.user_eval_metric is not None
                        else ""
                    )
                    reason = resolve_http_reason_twins(
                        column_config,
                        canonical_name=column_config["name"],
                        historical_name=f"{metric_name}-{column_config['name']}",
                    )
                    if reason is not None:
                        self.experiment_dataset.columns.add(reason)
                        return reason
                lookup = {
                    "dataset": column_config["dataset"],
                    "source": column_config["source"],
                    "source_id": column_config["source_id"],
                    "deleted": False,
                    "defaults": {
                        key: column_config[key] for key in ("name", "data_type")
                    },
                }

            # Now try to get or create the column
            # This is safe because we have the dataset locked
            try:
                column, created = Column.objects.get_or_create(**lookup)
            except Exception:
                # Another task created it between our check and create
                # Retry to get the existing column
                column = Column.objects.get(
                    dataset=column_config["dataset"],
                    source=column_config["source"],
                    source_id=column_config["source_id"],
                    deleted=False,
                )
                created = False

            # Labels and result types are mutable attributes, not identity.
            # Reuse the score/reason column (and its cells) after a source rename.
            if http_source:
                changed_fields = []
                for field in ("name", "data_type"):
                    if getattr(column, field) != column_config[field]:
                        setattr(column, field, column_config[field])
                        changed_fields.append(field)
                if changed_fields:
                    column.save(update_fields=changed_fields)

            if created:
                # FIX: Set status to RUNNING for experiment eval columns.
                # Column model defaults to COMPLETED, but eval columns that haven't
                # processed yet should be RUNNING to prevent premature experiment completion.
                if self.experiment_dataset:
                    column.status = StatusType.RUNNING.value
                    column.save(update_fields=["status"])
                else:
                    column_order = dataset_obj.column_order
                    column_order.append(str(column.id))
                    dataset_obj.column_order = column_order
                    dataset_obj.save(update_fields=["column_order"])

            # Always (re)link the column to the EDT M2M for experiments.
            # M2M.add is idempotent, so safe on existing rows. This heals any
            # column that was created previously without the M2M link
            # (e.g. earlier reason-column code paths) — the grid serializer
            # filters by exp_dataset.columns, so unlinked columns never
            # render even if they exist in the DB.
            if self.experiment_dataset:
                self.experiment_dataset.columns.add(column)

        return column

    def _create_reason_column(self, dataset, reason_column_name, parent_column=None):
        """Create a reason column for the evaluation results.

        The reason column's source_id must key off its *eval* column id
        (canonical pattern `{eval_col.id}-sourceid-{metric_id}`), not the
        output/source column id. For datasets `self.replace_column_id`
        already resolves to the eval column id via the is_only_eval branch
        of load_user_eval_metric. For experiments it's the output column
        id, so either the caller passes `parent_column` explicitly
        (empty_or_create_evals_column has the just-created eval column in
        scope) or we look it up by the experiment eval column's
        deterministic source_id.
        """
        # Guard: if the eval was stopped or deleted while we were running,
        # don't create a new reason column — it would be orphaned.
        from model_hub.services.experiment_utils import is_user_eval_stopped

        if is_user_eval_stopped(self.user_eval_metric_id):
            return None

        source = SourceChoices.EVALUATION_REASON.value
        source_id = f"{self.replace_column_id}-sourceid-{self.user_eval_metric_id}"
        if self.experiment_dataset:
            reason_column_name = (
                f"{self.user_eval_metric.name}-{self.column.name}-reason"
            )
            parent_col_id = None
            if parent_column is not None:
                parent_col_id = parent_column.id
            else:
                eval_col_source_id = f"{self.experiment_dataset.id}-{self.column.id}-sourceid-{self.user_eval_metric_id}"
                parent_col_id = (
                    Column.objects.filter(
                        source=SourceChoices.EXPERIMENT_EVALUATION.value,
                        source_id=eval_col_source_id,
                        deleted=False,
                    )
                    .values_list("id", flat=True)
                    .first()
                )
            if parent_col_id is not None:
                source_id = f"{parent_col_id}-sourceid-{self.user_eval_metric_id}"
        elif self.optimize:
            source = SourceChoices.OPTIMISATION_EVALUATION.value
            source_id = f"{self.optimize.id}-sourceid-{self.user_eval_metric_id}"
        column_config = {
            "name": reason_column_name,
            "data_type": "text",
            "source": source,
            "source_id": source_id,
            "dataset": dataset,
        }
        return self._create_or_update_column(dataset, column_config, new_column=True)

    def _get_input_type(self, input):
        """Determine input types for a dictionary of inputs."""
        input_type = {}
        for key, value in input.items():
            input_type[key] = detect_input_type(value)
        return input_type

    def _cell_usage_event_id(self, row) -> str | None:
        """The id of the usage event of ``row``'s cell. None unless the task that
        evaluates the rows is known: see ``usage_scope``."""
        if self.usage_scope is None:
            return None
        return activity_event_id(
            self.usage_scope,
            "cell_eval",
            self.user_eval_metric_id,
            # A first run makes the column, and its second try finds it.
            self.replace_column_id
            or (self.usage_column_id if self.is_only_eval else ""),
            self.usage_column_id,
            row.id,
        )

    def _emit_cell_usage(self, eval_instance, api_call_log_row, row):
        """Bill one evaluated cell. Billing never fails the cell, but a lost
        charge is logged."""
        try:
            try:
                from ee.usage.schemas.events import UsageEvent
            except ImportError:
                UsageEvent = None
            try:
                from ee.usage.services.config import BillingConfig
            except ImportError:
                BillingConfig = None
            try:
                from ee.usage.services.emitter import emit
            except ImportError:
                emit = None
            try:
                from ee.usage.utils.event_properties import token_usage_properties
            except ImportError:

                def token_usage_properties(token_usage):
                    return {}

            emit_org_id = str(
                self.organization_id
                or (
                    self.user_eval_metric.organization.id
                    if self.user_eval_metric
                    else ""
                )
            )
            billing_config = None
            if BillingConfig is not None:
                billing_config = BillingConfig.get()
            emit_org_id = str(
                self.organization_id
                or (
                    self.user_eval_metric.organization.id
                    if self.user_eval_metric
                    else ""
                )
            )
            eval_cost = getattr(eval_instance, "cost", None) or {}
            own_key = paid_with_own_key(eval_instance)
            llm_cost, cost_unknown = eval_llm_cost(
                eval_cost,
                eval_instance,
                model=getattr(self.user_eval_metric, "model", None),
                eval_id=(
                    str(self.user_eval_metric.id)
                    if self.user_eval_metric is not None
                    else ""
                ),
            )
            base_per_run_fee = (
                billing_config.get_eval_per_run_fee() if billing_config else 0
            )
            fee_waived = False
            per_run_fee = base_per_run_fee
            if base_per_run_fee and emit_org_id:
                try:
                    from ee.usage.services.scoped_credits import (
                        resolve_eval_per_run_fee_for_org,
                    )

                    _eval_idem = (
                        f"eval_runner:{api_call_log_row.log_id}"
                        if api_call_log_row is not None
                        and getattr(api_call_log_row, "log_id", None)
                        else f"eval_runner:{self.replace_column_id}:{row.id}"
                    )
                    per_run_fee, fee_waived = resolve_eval_per_run_fee_for_org(
                        emit_org_id, base_per_run_fee, idempotency_key=_eval_idem
                    )
                except Exception:  # noqa: BLE001 - waiver lookup must never break eval billing
                    logger.warning("eval_fee_waiver_lookup_failed", exc_info=True)
            actual_cost = llm_cost + per_run_fee
            _token_usage = getattr(eval_instance, "token_usage", {})

            # Also compute fallback cost for comparison logging
            _fallback_cost = 0
            try:
                from agentic_eval.core_evals.fi_utils.token_count_helper import (
                    calculate_total_cost,
                )

                _effective_model = getattr(eval_instance, "_effective_model", None)
                _model = (
                    _effective_model
                    if isinstance(_effective_model, str) and _effective_model
                    else (self.user_eval_metric.model or "unknown")
                )
                _fallback = calculate_total_cost(_model, _token_usage)
                _fallback_cost = _fallback.get("total_cost") or 0
            except Exception:
                pass

            logger.info(
                "eval_cost_breakdown",
                eval_id=str(self.user_eval_metric.id),
                model=self.user_eval_metric.model,
                llm_cost=eval_cost.get("total_cost") if own_key else llm_cost,
                per_run_fee=per_run_fee,
                actual_cost=actual_cost,
                fallback_calculated_cost=_fallback_cost,
                **(OWN_KEY_EVENT_PROPERTIES if own_key else {}),
                token_usage=getattr(eval_instance, "token_usage", {}),
            )

            credits = (
                0.0
                if (fee_waived and actual_cost <= 0)
                else (
                    billing_config.calculate_ai_credits(actual_cost)
                    if billing_config
                    else 0
                )
            )

            try:
                from ee.usage.schemas.event_types import BillingEventType
            except ImportError:
                BillingEventType = None

            _is_code_eval = is_code_check(self.eval_template, eval_instance)
            column_model = self.user_eval_metric.model
            eval_event_type = (
                BillingEventType.CODE_EVALUATOR.value
                if _is_code_eval and BillingEventType is not None
                # Can only remove the Jev label from what the column gives.
                else _without_unconfigured_jev_label(
                    _get_api_call_type(column_model),
                    column_model,
                    self.eval_template,
                    getattr(self.user_eval_metric, "config", None),
                )
            )
            if not (_is_code_eval and BillingEventType is not None):
                logged_type = getattr(
                    getattr(api_call_log_row, "api_call_type", None), "name", None
                )
                eval_event_type = _reconcile_turing_api_call_type(
                    _promote_routed_turing_api_call_type(
                        eval_event_type,
                        logged_type,
                        evaluator=eval_instance,
                    ),
                    column_model,
                    evaluator=eval_instance,
                    api_call_log_row=api_call_log_row,
                )
            if (
                emit is not None
                and UsageEvent is not None
                and BillingEventType is not None
            ):
                cell_workspace_id = getattr(self, "workspace_id", None) or getattr(
                    getattr(self, "dataset", None), "workspace_id", None
                )
                # Jev is billed the one way every eval path bills it (the
                # flat per-run fee, attempt-stable ids); anything else, or
                # a build without the Jev module, is billed as before.
                if not _emit_jev_usage(
                    eval_instance,
                    org_id=emit_org_id,
                    # The cell's own id: a retry of the task logs the call anew.
                    run_id=self._cell_usage_event_id(row)
                    or (
                        str(api_call_log_row.log_id)
                        if api_call_log_row is not None
                        else f"{self.replace_column_id}:{row.id}"
                    ),
                    workspace_id=cell_workspace_id,
                ):
                    event_props = {
                        "source": self.source,
                        "source_id": str(
                            self.source_id
                            or (
                                str(self.user_eval_metric.template.id)
                                if self.user_eval_metric
                                else ""
                            )
                        ),
                        "workspace_id": str(cell_workspace_id or ""),
                        "unit": "check" if _is_code_eval else "run",
                        # One run on every plan. Plans sold before Pricing V2
                        # pay one credit for it, whatever the model cost.
                        "count_is_runs": True,
                        "legacy_credits": str(credits),
                        **token_usage_properties(_token_usage),
                    }
                    # The model cost is recorded either way (the per-run fee
                    # alone on an unpriced model). A price the evaluator reports
                    # as unknown is flagged: old plans pay nothing for that run.
                    # An evaluator that reports no cost at all is not flagged.
                    event_props["raw_cost_usd"] = str(actual_cost)
                    if cost_unknown:
                        event_props["pricing_source"] = "unknown"
                    if own_key:
                        event_props.update(OWN_KEY_EVENT_PROPERTIES)
                    if fee_waived:
                        event_props["eval_fee_waived"] = True
                    emit(
                        UsageEvent(
                            org_id=emit_org_id,
                            event_type=eval_event_type,
                            amount=0 if fee_waived else 1,
                            properties=event_props,
                            **usage_event_id_kwargs(self._cell_usage_event_id(row)),
                        )
                    )
        except Exception:
            logger.warning("eval_usage_emit_failed", exc_info=True)

    def _pinned_run_choice(self):
        """(pinned_model, crosses_model) for this run, resolved once."""
        cached = getattr(self, "_pinned_choice", None)
        if cached is not None:
            return cached
        if self.version_number is None or self.eval_template is None:
            return None, False
        from evaluations.engine import instance as _engine_instance

        pinned_run_choice = getattr(_engine_instance, "pinned_run_choice", None)
        if pinned_run_choice is None:
            return None, False

        metric = self.user_eval_metric
        self._pinned_choice = pinned_run_choice(
            self.eval_template,
            version_number=self.version_number,
            model=metric.model if metric is not None else None,
            runtime_config=metric.config if metric is not None else None,
            organization_id=str(self.organization_id) if self.organization_id else None,
            keep_model=getattr(self, "keep_selected_model", False),
        )
        return self._pinned_choice

    def _charged_model(self):
        """The model this run is limit-checked, debited and recorded under."""
        metric = self.user_eval_metric
        pinned_model, _ = self._pinned_run_choice()
        return pinned_model or (metric.model if metric is not None else None)

    def _refuse_pinned_model_without_key(self):
        """Refuse a pinned model with no key before anything is charged."""
        if getattr(self, "_pinned_model_key_checked", False):
            return
        if self.version_number is None or self.eval_template is None:
            return
        from evaluations.engine import instance as _engine_instance

        refuse_pinned_model_without_key = getattr(
            _engine_instance, "refuse_pinned_model_without_key", None
        )
        if refuse_pinned_model_without_key is None:
            self._pinned_model_key_checked = True
            return

        refuse_pinned_model_without_key(
            self.eval_template,
            version_number=self.version_number,
            organization_id=str(self.organization_id) if self.organization_id else None,
            workspace_id=str(self.workspace_id) if self.workspace_id else None,
            choice=self._pinned_run_choice(),
        )
        self._pinned_model_key_checked = True

    def _error_localizer_enabled(self, *, selected_row=False):
        metric = self.user_eval_metric
        if metric is None:
            return False
        if selected_row:
            run_config = (metric.config or {}).get("run_config") or {}
            # Only selected dataset runs let a saved False override legacy flags.
            if "error_localizer_enabled" in run_config:
                return bool(run_config["error_localizer_enabled"])
        effective_template = getattr(self, "eval_template", None) or metric.template
        return bool(
            metric.error_localizer
            or getattr(effective_template, "error_localizer_enabled", False)
        )

    def _process_eval_result(self, row, mappings, *, selected_row=False):
        """Process evaluation for a single row"""
        config = self.update_config_list_values(
            self.user_eval_metric.config.get("config"), row
        )
        status = CellStatus.PASS.value
        api_call_log_row = None

        try:
            if not isinstance(mappings, dict):
                raise EvalConfigError(EVAL_NO_MAPPING_REASON)
            # Extract base column IDs from mappings (remove JSON paths like uuid.field)
            # Skip special mapping values like "output" and "prompt_chain"
            base_column_ids = []
            for v in mappings.values():
                # One variable can be mapped to a list of columns.
                for one in v if isinstance(v, list) else [v]:
                    if one and not _is_special_mapping_value(one):
                        base_col_id, _ = _extract_column_id_and_path(str(one))
                        if base_col_id:
                            base_column_ids.append(base_col_id)

            col_map = read_evaluation_column_types(
                base_column_ids, dataset_id=row.dataset_id
            )
            api_call_log_row = self._handle_api_call(row, mappings, config)
            if getattr(self, "_native_preview", False):
                self._native_log = api_call_log_row
            (
                eval_result,
                required_field_error,
                mapping_error,
                config_error,
                eval_instance,
                partial_input_warning,
            ) = self._run_evaluation(row, mappings, config)
            # Format response first so we can access the formatted data
            response = self._format_response(
                eval_result, partial_input_warning=partial_input_warning
            )
            # Reason column is always-on for experiments (matches dataset
            # behavior in develop_dataset.py:7102-7128). For datasets we
            # still respect the legacy config.reason_column flag.
            wants_reason = bool(
                self.experiment_dataset
            ) or self.user_eval_metric.config.get("reason_column")
            if wants_reason and not self.optimize:
                reason_column_name = f"{self.user_eval_metric.name}-reason"
                reason_column = self._create_reason_column(
                    self.dataset, reason_column_name
                )
                if reason_column is not None:
                    self._create_reason_cell(
                        self.dataset,
                        reason_column,
                        row,
                        response,
                        response.get("reason"),
                        CellStatus.PASS.value,
                    )
            formatter = getattr(eval_instance, "format_result", None)
            # A decision model scores its answer with the map of its own settings.
            self._evaluator_scores = (
                getattr(eval_instance, "_choice_scores", None)
                if callable(formatter)
                else None
            )
            value = (
                formatter(response, self.eval_template)
                if callable(formatter)
                else self.format_output(response, row)
            )

            if api_call_log_row is not None:
                config_dict = json.loads(api_call_log_row.config)
                output_payload = {
                    "output": value,
                    "reason": (
                        response["reason"] if "reason" in response.keys() else None
                    ),
                }
                if response.get("warnings"):
                    output_payload["warnings"] = response["warnings"]
                config_dict.update({"output": output_payload})
                input_types = {}
                for key, mapping_value in mappings.items():
                    base_col_id, _ = (
                        _extract_column_id_and_path(str(mapping_value))
                        if mapping_value
                        else (None, None)
                    )
                    data_type = col_map.get(str(base_col_id)) if base_col_id else None
                    input_types[key] = (
                        data_type
                        if data_type in ["image", "images", "audio"]
                        else "text"
                    )
                config_dict.update({"input_data_types": input_types})
                api_call_log_row.config = json.dumps(config_dict)
                api_call_log_row.save()

                self._handle_api_call_status(api_call_log_row, CellStatus.PASS.value)

            # Post-eval cost-based usage emit
            self._emit_cell_usage(eval_instance, api_call_log_row, row)

            # Trigger error localization when enabled either on the dataset binding
            # (UserEvalMetric) or directly on the eval template.
            effective_template = self.eval_template or self.user_eval_metric.template
            should_run_error_localizer = self._error_localizer_enabled(
                selected_row=selected_row
            )
            if should_run_error_localizer and getattr(self, "_native_preview", False):
                self._preview_diagnostics(api_call_log_row, value, response, mappings)
            elif should_run_error_localizer:
                from model_hub.tasks.user_evaluation import (
                    trigger_error_localization_for_column,
                )

                cell = Cell.objects.filter(
                    column__id=self.replace_column_id,
                    row=row,
                    deleted=False,
                    dataset_id=row.dataset_id,
                    column__dataset_id=row.dataset_id,
                ).first()

                trigger_error_localization_for_column(
                    eval_template=effective_template,
                    config=config_error,
                    required_field=required_field_error,
                    mapping=mapping_error,
                    eval_result=value,
                    response=response,
                    cell=cell,
                    log_id=str(api_call_log_row.log_id) if api_call_log_row else None,
                    eval_config=(
                        self.user_eval_metric.config if self.user_eval_metric else None
                    ),
                )

        except EvaluationMetadataUnavailable as error:
            # No provider or usage call started. Terminalize the paired reason
            # cell too, so reruns cannot retain stale reasoning or stay RUNNING.
            # These writes are outside the metadata retry boundary.
            logger.warning("evaluation_metadata_unavailable", error_code=error.code)
            response = {"reason": str(error), "error_code": error.code}
            status = value = CellStatus.ERROR.value
            user_eval_metric = self.user_eval_metric
            if user_eval_metric is None:
                # Not reachable: this method reads the metric's config before
                # the try. Without the metric there is no reason cell to close.
                raise
            wants_reason = bool(self.experiment_dataset) or user_eval_metric.config.get(
                "reason_column"
            )
            if wants_reason and not self.optimize:
                reason_column = self._create_reason_column(
                    self.dataset, f"{user_eval_metric.name}-reason"
                )
                if reason_column is not None:
                    self._create_reason_cell(
                        self.dataset,
                        reason_column,
                        row,
                        response,
                        response["reason"],
                        status,
                    )
        except Exception as e:  # noqa: BLE001 - a failed row records the fixed reason; class only
            # Expected, handled validation failures (a required input was not
            # mapped/provided, or the eval targets a cell that already errored)
            # are user-driven, not bugs; the row is persisted as a failed result
            # below. Downgrade only those to warning so genuine errors keep
            # creating Sentry issues.
            refusal = input_too_large_refusal(e)
            row_id = getattr(row, "id", None)
            metric_id = getattr(self.user_eval_metric, "id", None)
            if refusal is not None:
                # Refused before any model call: the input's size, not a bug.
                logger.warning(
                    "Error in evaluation of row: input too large to grade",
                    error_code=INPUT_TOO_LARGE_NOT_SENT,
                    row_id=row_id,
                    metric_id=metric_id,
                )
            elif isinstance(e, UsageLimitDeclined):
                # Declined by the usage limiter before any model call.
                logger.warning(
                    "evaluation_row_usage_declined",
                    eval_id=str(self.user_eval_metric_id),
                    row_id=str(row.id),
                    status=e.status,
                )
                # Set by update_cell and run_evaluation_for_row; set.add is
                # thread safe.
                declined_row_ids = getattr(self, "_usage_declined_row_ids", None)
                if declined_row_ids is not None:
                    declined_row_ids.add(str(row.id))
            elif str(e).startswith("No input received") or str(e) == get_error_message(
                "EVALUATION_NOT_FOR_ERROR_CELL"
            ):
                logger.warning(
                    "Error in evaluation of row",
                    error_type=type(e).__name__,
                    row_id=row_id,
                    metric_id=metric_id,
                )
            else:
                # The judge's text can quote a provider's reply: log the class
                # and frames only.
                logger.error(
                    "Error in evaluation of row",
                    error_type=type(e).__name__,
                    row_id=row_id,
                    metric_id=metric_id,
                    exception_traceback=sanitized_exception_traceback(e),
                )

            # Use the centralized error handling function
            error_message = _failed_row_reason(e)

            response, status, value = self._handle_error(error_message)

            usage_error_code = get_usage_error_code(e)
            if usage_error_code:
                response["error_code"] = usage_error_code
            self._handle_api_call_status(api_call_log_row, CellStatus.ERROR.value)

            # Create reason column and cell with error status. Always-on for
            # experiments; respect legacy flag for datasets.
            wants_reason = bool(
                self.experiment_dataset
            ) or self.user_eval_metric.config.get("reason_column")
            if wants_reason and not self.optimize:
                reason_column_name = f"{self.user_eval_metric.name}-reason"
                reason_column = self._create_reason_column(
                    self.dataset, reason_column_name
                )
                if reason_column is not None:
                    if refusal is not None:
                        reason_text = str(refusal)
                    elif error_message:
                        reason_text = error_message
                    else:
                        reason_text = (
                            "No reasoning available. Please rerun the evaluation."
                        )
                    self._create_reason_cell(
                        self.dataset,
                        reason_column,
                        row,
                        {"reason": reason_text},
                        reason_text,
                        CellStatus.ERROR.value,
                    )

        return response, status, value

    def _handle_api_call(
        self,
        row,
        mappings,
        config=None,
        eval_template=None,
        org=None,
        preview=False,
        req_map=None,
    ):
        if req_map is None:
            req_map = {}
        """Handle API call logging and validation"""
        reference_id = (
            str(self.user_eval_metric_id)
            if self.user_eval_metric_id
            else eval_template.id
        )

        model = (
            self.user_eval_metric.model
            if self.user_eval_metric
            else ModelChoices.TURING_LARGE.value
        )
        from evaluations.engine.version_switch import build_from_version_enabled

        runtime_config = self.user_eval_metric.config if self.user_eval_metric else None
        billing_template = (
            eval_template
            if eval_template is not None
            else (self.eval_template if build_from_version_enabled() else None)
        )

        is_futureagi_eval = self.futureagi_eval

        # Resolve the lazy relations before mapping checks read them and before
        # logging/billing. Only this read is replayable; the logger and provider
        # must run at most once.
        workspace = read_evaluation_workspace(row)

        if not config.get("preview", False):
            input_token_count = self._get_input_token_count(row, mappings, config)
        else:
            input_token_count = self._get_input_token_count(
                row, mappings, config={"mapping": mappings}
            )

        server_fields = {
            "reference_id": reference_id,
            "is_futureagi_eval": is_futureagi_eval,
            "input_tokens": int(input_token_count),
        }
        # ``source_configs`` are set by the code that constructs the runner.
        source_configs = getattr(self, "source_configs", None) or {}
        if source_configs:
            server_fields.update(source_configs)
        # Version stamp for the Usage tab. A working-copy run records no
        # version; otherwise the version this runner resolved is written over
        # any version source_configs carried, so the record names the version
        # that actually ran.
        if getattr(self, "use_working_copy", False):
            server_fields["working_copy"] = True
            server_fields["version_id"] = None
            server_fields["version_number"] = None
        elif self._resolved_version:
            server_fields["version_id"] = str(self._resolved_version.id)
            server_fields["version_number"] = self._resolved_version.version_number
        # ``config`` is the metric's stored runtime config, or on a preview the
        # config ``process_eval_for_single_row`` built (with the dataset_id of
        # the row it runs on). Its keys are copied first, without the run
        # location keys (trace_id, project_id); the keys built above are
        # written over them, so a stored key with the same name does not
        # replace the value built here. ``dataset_id`` and ``source`` are in
        # the built keys only when ``source_configs`` has them; outside a
        # preview, the stored config's own dataset_id and source are left
        # out either way, so the record has the dataset_id and source the
        # runner was built with, or none (readers then use the row's own
        # source). A stored ``inputs_as_text`` is not recorded on either path:
        # the meter skips its audio check for it, and only a caller of the ask
        # path sets it. The mappings below are also written after the stored
        # keys.
        server_only_keys = (
            ("inputs_as_text",)
            if preview
            else ("dataset_id", "source", "inputs_as_text")
        )
        api_call_config = merge_under_server_fields(
            server_fields, config, server_only_keys=server_only_keys
        )
        if preview:
            required_field = req_map.get("required_field")
            mapping = req_map.get("mapping")
            api_call_config.update(
                {
                    # The preview runs on the same two lists, so this is where its
                    # examples are looked for.
                    "mappings": self.map_fields(
                        required_field,
                        mapping,
                        eval_template,
                        config,
                        columns=mappings,
                        mapped_keys=req_map.get("mapped_keys") or (),
                    )
                }
            )
        else:
            required_field, mapping = self._prepare_mapping_data(row, mappings)
            api_call_config.update(
                {
                    "mappings": self.map_fields(
                        required_field=required_field, mapping=mapping, config=config
                    )
                }
            )

        if log_and_deduct_cost_for_api_request is None:
            return None

        api_call_type = _get_api_call_type(
            model,
            template=billing_template,
            runtime_config=runtime_config,
            mappings=api_call_config.get("mappings"),
            inputs_as_text=bool(api_call_config.get("inputs_as_text")),
        )
        if eval_template is None:
            # Can only remove the Jev label: the main call hands no template.
            api_call_type = _without_unconfigured_jev_label(
                api_call_type, model, self.eval_template, runtime_config
            )

        target_org = org if org else self.user_eval_metric.organization
        if (
            api_call_type == APICallTypeChoices.TURING_LARGE_EVALUATOR.value
            and model in _ROUTABLE_TURING_MODELS
        ):
            self._enforce_routed_usage_limit(target_org, api_call_type)

        api_call_log_row = log_and_deduct_cost_for_api_request(
            target_org,
            api_call_type,
            config=api_call_config,
            source=self.source,
            source_id=(
                self.source_id
                if self.source_id
                else (
                    str(self.user_eval_metric.template.id)
                    if self.user_eval_metric
                    else None
                )
            ),
            workspace=workspace,
        )

        if not api_call_log_row:
            raise EvalConfigError(
                "API call not allowed : Error validating the api call."
            )

        if api_call_log_row.status == APICallStatusChoices.RATE_LIMITED.value:
            # The usage limiter declined this row: nothing is sent to the
            # model and nothing is charged.
            raise UsageLimitDeclined(api_call_log_row.status)

        if api_call_log_row.status != APICallStatusChoices.PROCESSING.value:
            error_message = get_error_for_api_status(api_call_log_row.status)
            raise EvalConfigError(error_message)

        logged_call_type = getattr(
            getattr(api_call_log_row, "api_call_type", None), "name", None
        )
        if (
            isinstance(logged_call_type, str)
            and logged_call_type
            and logged_call_type != api_call_type
        ):
            self._enforce_routed_usage_limit(
                target_org,
                logged_call_type,
                api_call_log_row=api_call_log_row,
            )

        return api_call_log_row

    def _enforce_routed_usage_limit(
        self, target_org, api_call_type: str, *, api_call_log_row=None
    ) -> None:
        """Check usage limits when audio/PDF inputs promote a Turing call to Large."""
        if target_org is None:
            return
        try:
            from ee.usage.services.metering import check_usage
        except ImportError:
            return
        usage_check = check_usage(str(target_org.id), api_call_type)
        if not usage_check.allowed:
            if api_call_log_row is not None:
                api_call_log_row.status = APICallStatusChoices.ERROR.value
                if hasattr(api_call_log_row, "save"):
                    api_call_log_row.save(update_fields=["status"])
            record_usage_limit_denial(target_org.id, usage_check)
            raise EvalUsageRefused.from_check(usage_check)

    def _http_row_recorded(self, row):
        """Check this row's receipt while the caller holds the HTTP fence."""
        context = (getattr(self, "source_configs", None) or {}).get("http_context")
        if context is None:
            return False
        from model_hub.services.http_run_recording import (
            recorded_http_evaluation_rows,
        )

        return str(row.pk) in recorded_http_evaluation_rows(
            context, self.user_eval_metric_id, [row.pk]
        )

    def _defer_http_result_cell(self, method, row, args):
        pending = _http_result_cells.get()
        if pending is None or pending[0] is not self or pending[1] != row.pk:
            return False
        # Preserve the Cell payload before later response formatting mutates it.
        frozen = (*args[:3], *deepcopy(args[3:]))
        pending[2].append((method, frozen))
        return True

    def _commit_http_result_cells(self, dataset, row, response, status):
        """Commit this invocation's reason/tags with its score and receipt."""
        pending = _http_result_cells.get()
        writes = (
            pending[2]
            if pending is not None and pending[0] is self and pending[1] == row.pk
            else []
        )
        token = _http_result_cells.set(None)
        try:
            for method, args in writes:
                getattr(self, method)(*args)
            if (
                not any(method == "_create_reason_cell" for method, _args in writes)
                and self.experiment_dataset
                and not self.optimize
                and isinstance(response, dict)
            ):
                column = self._create_reason_column(dataset, "reason")
                if column is not None:
                    self._create_reason_cell(
                        dataset, column, row, response, response.get("reason"), status
                    )
        finally:
            _http_result_cells.reset(token)

    def _record_http_evaluation(self, row, response, value, status):
        """Record a stored score cell in its endpoint run, under the HTTP fence."""
        context = (getattr(self, "source_configs", None) or {}).get("http_context")
        if context is None:
            return
        from model_hub.services.http_run_recording import (
            canonical_http_write,
            record_http_evaluation,
        )

        with canonical_http_write(
            context["experiment_id"],
            context["admission_id"],
            source_id=context["source_id"],
            operation="evaluation",
        ):
            record_http_evaluation(self, row, response, value, status)

    @fence_http_evaluation_write
    def _create_cell(self, dataset, column, row, response, value, status):
        """Create or update cell with evaluation results"""
        if self._http_row_recorded(row):
            return
        # Guard: don't write cell if experiment was cancelled while this
        # thread was running in the ThreadPoolExecutor.
        experiment_id = (getattr(self, "source_configs", None) or {}).get(
            "experiment_id"
        )
        if experiment_id:
            from model_hub.services.experiment_utils import is_experiment_cancelled

            if is_experiment_cancelled(uuid.UUID(str(experiment_id))):
                return

        # Guard: user issued a Stop on this eval via StopUserEvalView; the
        # eval's cells were reset to "User stopped evaluation" — don't let
        # a late worker finish overwrite that state.
        from model_hub.services.experiment_utils import is_user_eval_stopped

        if is_user_eval_stopped(self.user_eval_metric_id):
            self._record_http_evaluation(
                row,
                {"reason": "User stopped evaluation"},
                None,
                CellStatus.ERROR.value,
            )
            return

        cell_data = {
            "dataset": dataset,
            "column": column,
            "row": row,
            "value_infos": json.dumps(response),
            "value": value,
            "status": status,
        }

        if self.is_only_eval and self.replace_column_id:
            cell = Cell.objects.filter(
                column__id=self.replace_column_id, row=row, deleted=False
            ).first()
            if cell:
                try:
                    if status == CellStatus.ERROR.value:
                        from model_hub.utils.eval_cell_status import (
                            merge_error_value_infos,
                            prior_score_value,
                        )

                        preserved = prior_score_value(cell)
                        if preserved is not None:
                            cell_data["value"] = preserved
                            info_dict = (
                                dict(response)
                                if isinstance(response, dict)
                                else {"reason": str(response)}
                            )
                            cell_data["value_infos"] = merge_error_value_infos(
                                cell.value_infos,
                                info_dict,
                                preserved_value=preserved,
                            )
                    for key, val in cell_data.items():
                        setattr(cell, key, val)
                    cell.status = status
                    cell.save()
                    return
                except Exception as e:
                    logger.error(f"{e}")

        try:
            existing_cell = None
            if status == CellStatus.ERROR.value:
                existing_cell = Cell.objects.filter(
                    dataset=dataset,
                    column=column,
                    row=row,
                    deleted=False,
                ).first()
                if existing_cell is not None:
                    from model_hub.utils.eval_cell_status import (
                        merge_error_value_infos,
                        prior_score_value,
                    )

                    preserved = prior_score_value(existing_cell)
                    if preserved is not None:
                        cell_data["value"] = preserved
                        info_dict = (
                            dict(response)
                            if isinstance(response, dict)
                            else {"reason": str(response)}
                        )
                        cell_data["value_infos"] = merge_error_value_infos(
                            existing_cell.value_infos,
                            info_dict,
                            preserved_value=preserved,
                        )
            # Create or update cell
            Cell.objects.update_or_create(
                dataset=dataset,
                column=column,
                row=row,
                defaults={
                    "value_infos": cell_data["value_infos"],
                    "value": cell_data["value"],
                    "status": cell_data["status"],
                },
            )
            self._commit_http_result_cells(dataset, row, response, status)
            self._record_http_evaluation(row, response, value, status)
            from model_hub.services.native_eval_score_sync import (
                sync_native_eval_score_ref,
            )

            sync_native_eval_score_ref(
                source_configs=getattr(self, "source_configs", None),
                user_eval_metric_id=self.user_eval_metric_id,
                row_id=row.id,
                value=value,
                response=response,
                status=status,
                output_column_id=(
                    self.column.id
                    if getattr(self, "column", None) is not None
                    else None
                ),
                choice_scores=(
                    self._effective_choice_scores()
                    if hasattr(self, "_effective_choice_scores")
                    else None
                ),
            )
        except Exception as e:
            logger.error(
                "eval_runner_cell_upsert_failed",
                error_type=type(e).__name__,
                exception_traceback=sanitized_exception_traceback(e),
            )
            # The result was not stored, so the cell keeps its RUNNING state.
            # Fail the row so the caller finishes it instead of counting it as
            # a success.
            raise

    def _get_required_fields_and_mappings(
        self, user_eval_metric=None, mapping=None, config=None, required_field=None
    ):
        """
        Get required fields and their mappings from user evaluation metric configuration.

        Returns:
            tuple: (required_fields, field_mappings) where:
                - required_fields (list): List of required field IDs
                - field_mappings (dict): Dictionary mapping field names to their IDs
        """

        if user_eval_metric:
            self.user_eval_metric = user_eval_metric
            self.eval_template = self._prepare_template(user_eval_metric.template)

        if not self.user_eval_metric or not self.eval_template:
            return [], {}

        effective_config = self._get_effective_eval_config()
        run_prompt_column = effective_config.get("run_prompt_column", False)
        mappings = self.user_eval_metric.config.get("mapping")

        col_ids = list(mappings.values())
        if not mapping:
            mapping = col_ids  #  just to get required fields
        final_mapping = []
        final_required_field = []

        can_infer_prompt = False
        if run_prompt_column and col_ids:
            try:
                output_col = Column.objects.get(
                    id=col_ids[0], dataset_id=self.user_eval_metric.dataset_id
                )
                RunPrompter.objects.get(
                    id=output_col.source_id, dataset_id=self.user_eval_metric.dataset_id
                )
                can_infer_prompt = True
            except (Column.DoesNotExist, RunPrompter.DoesNotExist):
                pass

        for key, data in enumerate(mapping):
            if data:
                final_mapping.append(data)
                final_required_field.append(col_ids[key])
            if can_infer_prompt:
                break
        if effective_config.get("eval_type_id") == "DeterministicEvaluator":
            return final_required_field, final_mapping

        return final_required_field, final_mapping

    def map_fields(
        self,
        required_field,
        mapping,
        eval_template=None,
        config=None,
        bypass=False,
        columns=None,
        mapped_keys=(),
    ):
        """The inputs of one run, with everything else its evaluator is told.

        ``mapped_keys`` are inputs that are mapped, also where this run has no value
        for them: such an input is empty, and one that nobody mapped is refused.

        ``columns`` is the saved mapping of a dataset preview: corrections of a
        dataset are kept under its columns and not under the eval's variables.
        """
        input_required_field = list(required_field or [])
        inputs = dict(zip(input_required_field, mapping or [], strict=False))
        if eval_template:
            self.eval_template = self._prepare_template(eval_template)
            # Invalidate memoized effective config — caller swapped the template.
            self._effective_config_cache = None
            self._effective_config_cache_key = None

        effective_config = self._get_effective_eval_config()

        if self.eval_template and self.futureagi_eval:
            if bypass:
                final_required_field = []
                final_mapping = []
                for key, data in enumerate(mapping):
                    if data:
                        final_mapping.append(data)
                        final_required_field.append(key)
            else:
                (
                    final_required_field,
                    final_mapping,
                ) = self._get_required_fields_and_mappings(
                    user_eval_metric=self.user_eval_metric,
                    mapping=mapping,
                    config=config,
                    required_field=required_field,
                )

            few_shot_examples = self._feedback_examples(
                final_mapping, final_required_field
            )

            required_field.append("few_shots")
            mapping.append(few_shot_examples)

        if (
            self.eval_template
            and self.futureagi_eval
            and "criteria" not in required_field
        ):
            required_field.append("criteria")
            mapping.append(
                self.eval_template.criteria if not self.criteria else self.criteria
            )

        if self.futureagi_eval:
            required_field.append("eval_name")

            mapping.append(self.eval_template.name)

            required_field.append("required_keys")
            runtime_eval_config = (
                config if bypass and isinstance(config, dict) else effective_config
            )
            if bypass:
                mapping.append(runtime_eval_config.get("required_keys"))
            else:
                mapping.append(effective_config.get("required_keys"))

            # Pass param_modalities for validation
            if "param_modalities" in runtime_eval_config:
                required_field.append("param_modalities")
                mapping.append(runtime_eval_config.get("param_modalities"))

            # Pass parameter descriptions so deterministic evaluator can provide
            # explicit variable-to-key context to the model.
            if "config_params_desc" in runtime_eval_config:
                required_field.append("config_params_desc")
                if bypass:
                    mapping.append(runtime_eval_config.get("config_params_desc", {}))
                else:
                    mapping.append(effective_config.get("config_params_desc"))

        if effective_config.get("eval_type_id") in (
            "CustomPromptEvaluator",
            "AgentEvaluator",
        ):
            from model_hub.models.choices import OwnerChoices

            if not self.futureagi_eval and "few_shots" not in required_field:
                # Match the write side's column-id keying so retrieval hits.
                if self.user_eval_metric:
                    (
                        resolved_required_field,
                        resolved_mapping,
                    ) = self._get_required_fields_and_mappings(
                        user_eval_metric=self.user_eval_metric,
                        mapping=mapping,
                        config=config,
                        required_field=required_field,
                    )
                elif columns is not None:
                    # As a run of the column names them: without the empty inputs.
                    filled = [
                        (str(columns.get(key) or key), value)
                        for key, value in zip(required_field, mapping, strict=False)
                        if value
                    ]
                    resolved_required_field = [name for name, _ in filled]
                    resolved_mapping = [value for _, value in filled]
                else:
                    resolved_required_field = list(required_field)
                    resolved_mapping = list(mapping)
                few_shot_examples = self._feedback_examples(
                    resolved_mapping, resolved_required_field
                )
                required_field.append("few_shots")
                mapping.append(few_shot_examples)

            template_required_keys = list(effective_config.get("required_keys") or [])
            if getattr(self.eval_template, "owner", None) == OwnerChoices.USER.value:
                runtime_key_config = {"required_keys": template_required_keys}
                for key in ("rule_prompt", "system_prompt", "criteria", "messages"):
                    if key in effective_config:
                        runtime_key_config[key] = effective_config[key]
                sync_required_keys_from_prompt(
                    runtime_key_config,
                    extra_allowed_keys=input_required_field,
                )
                template_required_keys = runtime_key_config.get("required_keys") or []
            required_field.append("required_keys")
            mapping.append(template_required_keys)

            # Forward optional_keys so the evaluator knows which keys are
            # allowed to be missing at run time.
            #
            # Policy:
            #   - System evals: honor the explicit `optional_keys` list from
            #     the YAML (enforces truly-required keys).
            #   - User evals: treat ALL required_keys as optional. Users can
            #     use Jinja2 templating (`{% if input %}...{% endif %}`) in
            #     their rule_prompt to handle nulls however they want — we
            #     shouldn't block the run when a field is empty. One that
            #     nobody mapped, or whose column is gone, is named to the
            #     evaluator, which refuses it as for the SDK, the CI and the
            #     tasks, unless the criteria handle it: "Is it justified by
            #     {{reference}}?" passed without a reference.
            is_system_eval = (
                getattr(self.eval_template, "owner", None) == OwnerChoices.SYSTEM.value
            )
            if is_system_eval:
                declared_optional = effective_config.get("optional_keys")
                if declared_optional is not None:
                    required_field.append("optional_keys")
                    mapping.append(declared_optional)
            else:
                # User eval → everything is optional.
                required_field.append("optional_keys")
                mapping.append(list(template_required_keys))
                declared = effective_config.get("optional_keys") or []
                unmapped = [
                    key
                    for key in template_required_keys
                    if not was_given(inputs, key)
                    and key not in declared
                    and key not in mapped_keys
                ]
                if unmapped:
                    required_field.append("unmapped_keys")
                    mapping.append(unmapped)
        elif self.user_eval_metric_id == "CustomPromptEvaluator":
            required_field.append("required_keys")
            mapping.append(config.get("required_keys"))

        return dict(zip(required_field, mapping, strict=False))

    def load_user_eval_metric(self):
        """Load UserEvalMetric and EvalTemplate based on ID."""
        try:
            self.criteria = None
            self.user_eval_metric = UserEvalMetric.objects.get(
                id=self.user_eval_metric_id
            )
            # Only set dataset if not already explicitly set by caller
            # (e.g., for base evaluations where experiment.dataset differs from user_eval_metric.dataset)
            if self.dataset is None:
                self.dataset = self.user_eval_metric.dataset
            self.eval_template = self._prepare_template(self.user_eval_metric.template)

            if not self.organization_id and self.dataset:
                self.organization_id = self.dataset.organization.id
                self.workspace_id = (
                    self.dataset.workspace.id if self.dataset.workspace else None
                )

            effective_config = self._get_effective_eval_config()
            self.futureagi_eval = (
                True
                if effective_config.get("eval_type_id") in FUTUREAGI_EVAL_TYPES
                else False
            )
            logger.info(
                f" ----- INSIDE EvaluationRunner : function load_user_eval_metric | futureagi_eval : {self.futureagi_eval} -----"
            )
            if self.experiment_dataset:
                self.replace_column_id = self.column.id if self.column else None

            if self.optimize:
                self.replace_column_id = (
                    self.optimize.column.id if self.optimize.column else None
                )
            if self.is_only_eval:
                # find the column with same source and source_id as the user eval metric
                self.replace_column_id = (
                    Column.objects.filter(
                        source=SourceChoices.EVALUATION.value,
                        source_id=str(self.user_eval_metric_id),
                        deleted=False,
                    )
                    .order_by("created_at")
                    .values_list("id", flat=True)
                )
                if self.replace_column_id:
                    self.replace_column_id = self.replace_column_id[0]
                    self.column = Column.objects.get(id=self.replace_column_id)
                # if  self.user_eval_metric.replace_column_id:
                #     self.replace_column_id = self.user_eval_metric.replace_column_id
        except ObjectDoesNotExist:
            raise ValueError(  # noqa: B904
                "Invalid UserEvalMetric ID or EvalTemplate does not exist."
            )

        # Fetch the eval class from the eval_type_id in the config — read
        # through the overlay so a pinned version that snapshots a different
        # eval_type_id (rare, but possible for user templates) resolves to
        # the correct class instead of the live template's.
        eval_type_id = self._get_effective_eval_config().get("eval_type_id")
        if eval_type_id == "DecisionTreeEvaluator":
            from model_hub.services.dag_eval_adapter import DecisionTreeEvaluator

            self.eval_class = DecisionTreeEvaluator
        else:
            from evaluations.engine.registry import get_eval_class

            self.eval_class = get_eval_class(eval_type_id)

    def update_config_list_values(self, config, row=None):
        # Prompt-template fields hold {{var}} placeholders resolved later by
        # the evaluator via the user's mapping — not column UUIDs/names.
        PROMPT_KEYS = {"rule_prompt", "system_prompt", "criteria", "instructions"}
        if config:
            config = config.copy()
            for key, value in config.items():
                # Check if the value is a comma-separated string
                if isinstance(value, str) and "," in value and key not in PROMPT_KEYS:
                    # Split the string by commas and update the value as a list
                    config[key] = value.split(",")
                # Check if the key is 'comparator' and if its value matches a known function
                elif key == "comparator" and isinstance(value, str):
                    comparator_class = globals().get(value)
                    if comparator_class is None:
                        raise EvalConfigError(f"Comparator '{value}' not found.")
                    config[key] = comparator_class()  # Instantiate comparator
                # Handle both string and list values for dynamic ID replacement
                if isinstance(value, str):
                    if key not in PROMPT_KEYS:
                        config[key] = self._replace_dynamic_ids(value, row)
                elif isinstance(value, list):
                    # Process each item in the list
                    config[key] = [
                        (
                            self._replace_dynamic_ids(item, row)
                            if isinstance(item, str)
                            else item
                        )
                        for item in value
                    ]

            return config
        return {}

    def _replace_dynamic_ids(self, value, row):
        """Helper method to replace dynamic IDs in a string value.

        Supports:
        - {{column_uuid}} - Gets full cell value by column UUID
        - {{column_uuid.json.path}} - Gets nested JSON value by UUID
        - {{column_name}} - Gets full cell value by column name
        - {{column_name.json.path}} - Gets nested JSON value by name (e.g., {{input.year}})
        """
        if not isinstance(value, str):
            return value

        if re.search(r"\{{.*?\}}", value):
            matches = re.findall(r"\{{(.*?)\}}", value)
            for match in matches:
                logger.debug(f"Processing dynamic ID match: {match}")
                try:
                    # Extract column reference and optional JSON path
                    column_ref, json_path = _extract_column_id_and_path(match)

                    # Handle placeholder replacement for output column
                    if str(column_ref) == str(self.replace_column_id):
                        column_ref = str(self.column.id)

                    if row:
                        try:
                            # Try to find column by UUID first, then by name
                            column = _resolve_column_reference(
                                column_ref, self.dataset.id
                            )
                            if not column:
                                raise EvalConfigError(
                                    f"Column '{column_ref}' not found in dataset"
                                )

                            cell = Cell.objects.get(
                                column=column,
                                row=row,
                                dataset_id=row.dataset_id,
                                column__dataset_id=row.dataset_id,
                            )
                            if cell.status == CellStatus.ERROR.value:
                                raise ValueError(
                                    get_error_message("EVALUATION_NOT_FOR_ERROR_CELL")
                                )
                            # Apply JSON path resolution if needed
                            cell_value = _get_cell_value_with_json_path(cell, json_path)
                            value = value.replace(
                                f"{{{{{match}}}}}",
                                str(cell_value) if cell_value is not None else "",
                            )
                        except Cell.DoesNotExist:
                            raise EvalConfigError(  # noqa: B904
                                f"Cell with column='{column_ref}' and row={row} not found."
                            )
                        except Exception as e:
                            if str(e) == get_error_message(
                                "EVALUATION_NOT_FOR_ERROR_CELL"
                            ):
                                raise ValueError(  # noqa: B904
                                    get_error_message("EVALUATION_NOT_FOR_ERROR_CELL")
                                )
                            raise EvalConfigError(  # noqa: B904
                                f"Error resolving column '{column_ref}'."
                            )
                    else:
                        value = value.replace(f"{{{{{match}}}}}", match)
                except ValueError as e:
                    logger.error(f"Error replacing dynamic ID: {str(e)}")
                    raise e
        return value

    def _effective_choice_config(self):
        """The live/saved definition's choices, with its own scores."""
        from evaluations.engine.instance import choice_score_override

        self._get_effective_eval_config()
        choices = version_choice_config(
            self.eval_template, self._saved_choice_version()
        )
        own_map = getattr(self, "_evaluator_scores", None)
        if isinstance(own_map, dict) and own_map:
            # The recorded score is the one in the result cell.
            choices["choice_scores"] = own_map
            return choices
        runtime_config = getattr(self, "_runtime_config", None)
        user_eval_metric = getattr(self, "user_eval_metric", None)
        if runtime_config is None and user_eval_metric is not None:
            runtime_config = user_eval_metric.config
        if not choices["choice_scores"]:
            tpl_scores = getattr(self.eval_template, "choice_scores", None)
            choices["choice_scores"] = (
                tpl_scores if isinstance(tpl_scores, dict) and tpl_scores else None
            )
        override = choice_score_override(runtime_config)
        if override is not None:
            # The web app saves the whole map with every binding, so it can be
            # older than the evaluator, and nothing tells an old copy from an
            # edit: the scores of the evaluator, or of the version that runs,
            # count. Only a choice it has without a score takes the binding's.
            scores = choices["choice_scores"] or {}
            labels = {*scores}
            labels.update(c for c in choices["choices"] or [] if isinstance(c, str))
            choices["choice_scores"] = {
                **scores,
                **{
                    k: v
                    for k, v in override.items()
                    if k not in scores and (not labels or k in labels)
                },
            } or None
        return choices

    def _effective_choice_scores(self):
        """The {label: score} map used by every dataset consumer."""
        return self._effective_choice_config()["choice_scores"]

    def format_output(
        self, result_data, row=None, eval_template=None, *, multi_choice=None
    ):
        if not self.eval_template:
            self.eval_template = self._prepare_template(eval_template)

        # Non-dataset callers: delegate to the extracted pure function
        if row is None:
            from evaluations.engine.formatting import format_eval_value

            if multi_choice is None:
                from evaluations.engine.runner import _resolve_effective_multi_choice

                multi_choice = _resolve_effective_multi_choice(
                    getattr(self, "eval_instance", None),
                    self.eval_template,
                )
            return format_eval_value(
                result_data,
                self.eval_template,
                multi_choice=multi_choice,
            )
        output_type = result_data.get("output")
        # If choice_scores exist, force choices processing
        if (
            self.eval_template
            and self.eval_template.choice_scores
            and output_type not in ("Pass/Fail",)
        ):
            output_type = "choices"
        value = None

        # Handle output type specific processing
        if output_type == "Pass/Fail":
            if _is_skipped_eval_result(result_data):
                from evaluations.result_status import SkippedValue

                return SkippedValue("N/A")
            data = result_data.get("data")
            # Function evals return data as dict (input kwargs), use failure flag
            if isinstance(data, dict):
                value = "Passed" if not result_data.get("failure") else "Failed"
            elif (
                self._get_effective_eval_config().get("eval_type_id")
                == "DeterministicEvaluator"
            ):
                if not self.eval_template.multi_choice:
                    data = data if data else []
                    value = data[0] if data else None
                else:
                    value = data
            else:
                value = "Passed" if not result_data.get("failure") else "Failed"
        elif output_type == "score":
            metrics = result_data.get("metrics", [])
            if not metrics:
                value = None
            else:
                metrics = metrics[:1]
                if len(metrics) == 1:
                    value = metrics[0].get("value")
                elif row:
                    # Create new columns for each metric
                    dataset = self.user_eval_metric.dataset
                    for metric in metrics[1:]:
                        metric_column_config = {
                            "name": f"{self.user_eval_metric.name}-{metric['id']}",
                            "data_type": "float",  # Assuming numeric values, adjust if needed
                            "source": (
                                self.column.source
                                if hasattr(self, "column")
                                else SourceChoices.EVALUATION.value
                            ),
                            "source_id": (
                                self.column.source_id
                                if hasattr(self, "column")
                                else self.user_eval_metric_id
                            ),
                            "dataset": dataset,
                        }
                        metric_column = self._create_or_update_column(
                            dataset, metric_column_config, new_column=True
                        )

                        # Create cell for this metric using _create_tags_cell
                        self._create_tags_cell(
                            dataset=dataset,
                            column=metric_column,
                            row=row,
                            response=result_data,
                            tag_values=metric.get("value"),
                            status=CellStatus.PASS.value,
                        )

                    # Return the complete metrics dictionary for the main column
                    value = metrics[0].get("value") if metrics else None
                else:
                    value = metrics[0].get("value") if metrics else None

        elif output_type == "numeric":
            # Handle numeric output type (e.g., clip_score, fid_score)
            metrics = result_data.get("metrics", [])
            if metrics:
                value = metrics[0].get("value")
            else:
                value = None
        elif output_type == "reason":
            value = result_data.get("reason")
        elif output_type == "choices":
            if _is_skipped_eval_result(result_data):
                from evaluations.result_status import SkippedValue

                return SkippedValue("N/A")
            choice_result = result_data.get("data")
            # Extract choice from nested {"result": "choice"} objects
            if isinstance(choice_result, dict):
                choice_result = (
                    choice_result.get("result")
                    or choice_result.get("choice")
                    or next(iter(choice_result.values()), choice_result)
                )
            # Map choice string to numeric score via choice_scores
            from model_hub.utils.scoring import apply_choice_scores

            if (
                self.eval_template
                and self.eval_template.choice_scores
                and isinstance(choice_result, str)
            ):
                mapped = apply_choice_scores(
                    choice_result, self.eval_template.choice_scores
                )
                value = {
                    "score": mapped if mapped is not None else 0.0,
                    "choice": choice_result,
                }
            elif (
                self.eval_template
                and self.eval_template.choice_scores
                and isinstance(choice_result, list)
                and choice_result
            ):
                picked_scores = [
                    s
                    for s in (
                        apply_choice_scores(str(c), self.eval_template.choice_scores)
                        for c in choice_result
                    )
                    if s is not None
                ]
                mean = sum(picked_scores) / len(picked_scores) if picked_scores else 0.0
                value = {
                    "score": mean,
                    "choices": choice_result,
                }
            else:
                value = choice_result

        return value

    def _run_evaluation(self, row, mappings, config):
        """Run one evaluation for a single row with input validation."""
        # Build ordered inputs from mapping keys and row values.
        required_field, mapping = self._prepare_mapping_data(row, mappings)
        effective_config = self._get_effective_eval_config()
        config_copy = config.copy()
        kb_id = (
            str(self.user_eval_metric.kb_id)
            if self.user_eval_metric and self.user_eval_metric.kb_id
            else None
        )
        eval_instance = self._create_eval_instance(
            config=config,
            model=self.user_eval_metric.model,
            kb_id=kb_id,
        )

        config_error = self._prepare_eval_config(config_copy)
        required_field_error = required_field
        mapping_error = mapping

        def _is_mapped(mapping_config):
            """Return True when a key is mapped to any column."""
            if isinstance(mapping_config, list):
                return any(mapping_config)
            return bool(mapping_config)

        def _has_valid_mapping(mapping_config, dataset_id):
            """Return True when mapping resolves to a valid column or KB UUID."""
            items = (
                mapping_config if isinstance(mapping_config, list) else [mapping_config]
            )
            for item in items:
                if not item:
                    continue
                if _is_knowledge_base_uuid(item, row.dataset):
                    return True
                base_col_id, _ = _extract_column_id_and_path(str(item))
                if _resolve_column_reference(base_col_id, dataset_id):
                    return True
            return False

        # Mapping-validity check: a configured-but-unresolvable mapping is
        # a real config error regardless of eval type. Surface it before
        # the emptiness check so the user gets the specific error message.
        required_keys = []
        optional_keys = []
        is_user_custom_eval = False
        if effective_config:
            required_keys = effective_config.get("required_keys", [])
            optional_keys = effective_config.get("optional_keys", [])
            is_user_custom_eval = effective_config.get("custom_eval", False)

        # Emptiness rules live in the shared validator so dataset,
        # playground, tracing, and SDK paths apply the same logic.
        from model_hub.utils.eval_input_validation import (
            allow_empty_optional_keys,
            is_empty_value,
            validate_eval_inputs,
        )

        # Validate mapped required/optional keys only. Skip for user-built
        # custom evals so empty cells flow through to the eval (the template
        # can define explicit handling, e.g. a "No Input" choice). This keeps
        # the dataset path consistent with the eval playground, which never
        # applied this row-level guard. For custom evals the shared
        # validator below still enforces the all-empty safety net.
        keys_to_check = list(set(required_keys) | set(optional_keys))
        optional_key_set = (
            set(optional_keys or [])
            if effective_config and allow_empty_optional_keys(effective_config)
            else set()
        )
        if keys_to_check and not is_user_custom_eval:
            for key in keys_to_check:
                mapping_config = (
                    mappings.get(key) if isinstance(mappings, dict) else None
                )
                # Skip unmapped keys.
                if not _is_mapped(mapping_config):
                    continue
                # Raise if mapped key has no row value.
                if key not in required_field:
                    if not _has_valid_mapping(mapping_config, row.dataset_id):
                        raise EvalConfigError(
                            f"Invalid mapping for '{key}'. Please check your input mapping."
                        )
                    if key in optional_key_set:
                        continue
                    raise EvalConfigError(
                        f"No input received for '{key}'. Please check your input."
                    )
                if key in optional_key_set:
                    continue
                # Map back from key to row value via the ordered lists.
                value = mapping[required_field.index(key)]
                if is_empty_value(value):
                    raise EvalConfigError(
                        f"No input received for '{key}'. Please check your input."
                    )

        values_for_validation = {
            key: mapping[required_field.index(key)]
            for key in required_field
            if key in keys_to_check
        }
        mapped_keys_for_validation = set()
        # Mapped-but-unresolved keys count as empty so the all-empty
        # safety net can still fire for custom evals.
        for key in keys_to_check:
            mapping_config = mappings.get(key) if isinstance(mappings, dict) else None
            if _is_mapped(mapping_config):
                mapped_keys_for_validation.add(key)
                if key not in values_for_validation:
                    values_for_validation[key] = None

        validation_template = self.eval_template
        if effective_config != (getattr(self.eval_template, "config", None) or {}):
            # Confirmed validate_eval_inputs only reads `.config`.
            validation_template = SimpleNamespace(config=effective_config)

        partial_input_warning, _normalized_values = validate_eval_inputs(
            validation_template,
            values_for_validation,
            mapped_keys=mapped_keys_for_validation,
        )
        # The dataset path runs rows in parallel via ThreadPoolExecutor,
        # so we cannot stash this on self — sibling threads would race and
        # lose each other's warnings. Threaded through the return tuple
        # and into _format_response per-row instead.
        #
        # Note: the dataset path builds kwargs separately via map_fields
        # below, so normalized_values from the validator isn't fed into
        # eval_instance.run here. The map_fields path already handles
        # missing/empty cells; this validator's role on the dataset
        # path is the all-empty guard + warning attach.

        # Validate param modalities for function evals (deterministic evals
        # validate inside their own _validate_param_modalities).
        param_modalities = effective_config.get("param_modalities", {})
        if param_modalities and not self.futureagi_eval:
            for key in required_keys:
                if key not in param_modalities or key not in required_field:
                    continue
                value = mapping[required_field.index(key)]
                if value is None:
                    continue
                detected = detect_input_type(value)
                if not detected:
                    continue
                column_type = next(iter(detected.values()), None)
                if column_type is None:
                    continue
                supported = [
                    m.lower() if isinstance(m, str) else str(m).lower()
                    for m in param_modalities[key]
                ]
                col_lower = (
                    column_type.lower()
                    if isinstance(column_type, str)
                    else str(column_type).lower()
                )
                if col_lower not in supported:
                    allowed = ", ".join(str(m).title() for m in param_modalities[key])
                    received = (
                        column_type.title()
                        if isinstance(column_type, str)
                        else str(column_type).title()
                    )
                    raise EvalConfigError(
                        f"Input type mismatch for parameter '{key}': "
                        f"Expected {allowed}, but received {received}. "
                        f"Please check your evaluation mapping configuration and ensure "
                        f"the correct input type is mapped to '{key}'."
                    )

        _mapped = self.map_fields(
            required_field=required_field,
            mapping=mapping,
            config=config,
            # An absent key is rare: only then is it worth a look at its column.
            mapped_keys=mapped_columns(
                {k: v for k, v in mappings.items() if k not in required_field},
                row.dataset_id,
            )
            if isinstance(mappings, dict)
            else (),
        )

        if getattr(self.eval_template, "config", None):
            from model_hub.services.ground_truth_service import GroundTruthService

            GroundTruthService.inject_context(
                _mapped,
                self.eval_template,
                organization_id=self.organization_id,
                workspace_id=self.workspace_id,
            )

        from model_hub.utils.function_eval_params import merge_code_eval_kwargs

        binding_config = (
            self.user_eval_metric.config
            if self.user_eval_metric
            else config
            if isinstance(config, dict)
            else None
        )
        _mapped = merge_code_eval_kwargs(_mapped, self.eval_template, binding_config)

        _mapped = prepare_dataset_inputs(
            row,
            _mapped,
            effective_config,
            binding_config,
            template=self.eval_template,
            evaluator=eval_instance,
            organization_id=self.organization_id,
        )
        eval_result = eval_instance.run(**_mapped)
        if _evaluator_returned_no_result(eval_result):
            raise EvalConfigError(EVAL_NO_RESULT_REASON)

        return (
            eval_result,
            required_field_error,
            mapping_error,
            config_error,
            eval_instance,
            partial_input_warning,
        )

    def _prepare_mapping_data(self, row, mappings):
        """Prepare mapping data for evaluation"""
        required_field = []
        mapping = []
        required_field, mapping = process_mapping(
            mappings,
            row,
            self.replace_column_id,
            self.column.id,
            self._get_effective_eval_config().get("run_prompt_column", False),
            runner=self,
            eval_template_name=self.eval_template.name,
        )

        return required_field, mapping

    def _get_all_column_ids_being_used(self, user_eval_metric=None, config=None):
        if user_eval_metric:
            self.user_eval_metric = user_eval_metric

        # here we first retrieve all column ids being used in this eval
        # we retrieve this via getting the column ids inside config.mapping
        # and the column ids inside config.config.input

        # get all column ids from the mapping entry
        if not config:
            config = self.user_eval_metric.config
        mapping_column_ids_initial = list(config.get("mapping", {}).values())
        mapping_column_ids = [
            col_id
            for col_id in mapping_column_ids_initial
            if (
                isinstance(col_id, int)
                or (isinstance(col_id, str) and (self._is_uuid(col_id)))
            )
        ]

        # get all column ids from the config.input entry which is used in
        # deterministic evals
        deterministic_column_ids = config.get("config", {}).get("input", [])
        deterministic_column_ids = [
            column_id.strip() for column_id in deterministic_column_ids if column_id
        ]
        deterministic_column_ids = [
            column_id.replace("{{", "").replace("}}", "")
            for column_id in deterministic_column_ids
        ]
        # Extract base column reference (strip JSON path like "input.year" -> "input")
        deterministic_column_ids = [
            _extract_column_id_and_path(col_id)[0]
            for col_id in deterministic_column_ids
        ]
        deterministic_column_ids = list(set(deterministic_column_ids))

        # combine them
        all_column_ids = deterministic_column_ids + mapping_column_ids
        all_column_ids = list(set(all_column_ids))

        if self.experiment_dataset:
            # remove self.replace_column_id from all_column_ids
            all_column_ids = [
                column_id
                for column_id in all_column_ids
                if column_id != str(self.replace_column_id)
            ]
            # and add self.replace_column_id to the end of the list
            all_column_ids.append(str(self.column.id))

        elif self.optimize:
            # remove self.replace_column_id from all_column_ids
            all_column_ids = [
                column_id
                for column_id in all_column_ids
                if column_id != str(self.replace_column_id)
            ]
            # and add self.replace_column_id to the end of the list
            all_column_ids.append(str(self.column.id))

        return [id for id in all_column_ids if id]

    @staticmethod
    def _is_uuid(value):
        import uuid

        try:
            uuid.UUID(str(value))
            return True
        except ValueError:
            return False

    def _get_input_token_count(self, row, mappings, config=None):
        # here we first retrieve all column ids being used in this eval
        # we retrieve this via getting the column ids inside config.mapping
        # and the column ids inside config.config.input

        # once we get the column ids, we retrieve the cell values for each of these column ids
        # and calculate the token count for each of these cell values
        # we also calculate the token count for the rule prompt in deterministic evals

        """Prepare mapping data for evaluation"""
        cell_values_strings = []
        cell_values_image_urls = []
        column_ids = self._get_all_column_ids_being_used(config=config)

        # Batch fetch all cells in a single query with select_related
        if column_ids:
            cells = Cell.objects.filter(
                column__id__in=column_ids,
                row=row,
                dataset_id=row.dataset_id,
                column__dataset_id=row.dataset_id,
            ).select_related("column")
            cells_by_column = {str(cell.column_id): cell for cell in cells}

            for column_id in column_ids:
                cell = cells_by_column.get(str(column_id))
                if cell:
                    if cell.status == CellStatus.ERROR.value:
                        continue
                    if cell.column.data_type == DataTypeChoices.IMAGE.value:
                        cell_values_image_urls.append(cell.value)
                    else:
                        cell_values_strings.append(cell.value if cell.value else "")
                else:
                    logger.warning(
                        "unable to retrieve cell value for column id : %s",
                        column_id,
                    )
                    cell_values_strings.append("")

        input_words_string = " ".join(cell_values_strings)

        # calculate token count for the input rule prompt in deterministic evals
        try:
            if not config:
                config = self.user_eval_metric.config
            rule_prompt = config.get("config", {}).get("rule_prompt", "")
            input_words_string += " " + rule_prompt
        except Exception:
            logger.error(f"unable to retrieve rule prompt for column id : {column_id}")

        input_token_count = (
            count_tiktoken_tokens(input_words_string, cell_values_image_urls)
            if count_tiktoken_tokens
            else 0
        )
        return input_token_count

    def _managed_judge_billing(self):
        """Opt in to single-meter managed judge billing only without legacy billing."""
        if log_and_deduct_cost_for_api_request is not None:
            return None
        try:
            from evaluations.engine.instance import MANAGED_JUDGE_SINGLE_METER
        except ImportError:
            try:
                from model_hub._compat.ext_symbols import (
                    MANAGED_JUDGE_SINGLE_METER,
                )
            except ImportError:
                MANAGED_JUDGE_SINGLE_METER = "managed_judge_single_meter"
        return MANAGED_JUDGE_SINGLE_METER

    def _create_eval_instance(
        self,
        config,
        eval_class=None,
        model=ModelChoices.TURING_LARGE.value,
        kb_id=None,
        runtime_config=None,
        managed_judge_billing=None,
        organization_id=None,
        workspace_id=None,
        actor_user_id=None,
    ):
        """Create evaluation instance based on configuration.

        Delegates to evaluations.engine.instance.create_eval_instance() for the
        core logic. Preserves self.eval_class and self.criteria mutations that
        the dataset path depends on.
        """
        from evaluations.engine.instance import create_eval_instance
        from evaluations.engine.registry import get_eval_class
        from evaluations.engine.version_switch import build_from_version_enabled
        from model_hub.services.eval_template_as_of import is_template_version_copy

        if self.eval_template is not None:
            self.eval_template = self._prepare_template(self.eval_template)

        if eval_class:
            self.eval_class = eval_class
        elif not self.eval_class:
            eval_type_id = self._get_effective_eval_config().get("eval_type_id", "")
            if eval_type_id == "DecisionTreeEvaluator":
                from model_hub.services.dag_eval_adapter import DecisionTreeEvaluator

                self.eval_class = DecisionTreeEvaluator
            else:
                self.eval_class = get_eval_class(eval_type_id)

        eval_type_id = self._get_effective_eval_config().get("eval_type_id", "")
        if eval_type_id == "DecisionTreeEvaluator":
            from model_hub.services.dag_eval_adapter import DecisionTreeEvaluator

            org_id = self.organization_id
            workspace_id = self.workspace_id
            dataset = (
                self.optimize.dataset if self.optimize is not None else self.dataset
            )
            if dataset is not None:
                org_id = dataset.organization_id
                workspace_id = dataset.workspace_id
            raw_pass_threshold = getattr(self.eval_template, "pass_threshold", None)
            self.eval_instance = DecisionTreeEvaluator(
                dag=self._get_effective_eval_config().get("dag") or {},
                organization_id=org_id,
                workspace_id=workspace_id,
                tree_name=getattr(self.eval_template, "name", "decision-tree"),
                tree_model=getattr(self.eval_template, "model", None),
                pass_threshold=(
                    raw_pass_threshold if raw_pass_threshold is not None else 0.5
                ),
            )
            return self.eval_instance

        if runtime_config is None and self.user_eval_metric:
            runtime_config = self.user_eval_metric.config

        resolved_organization_id = organization_id or self.organization_id
        resolved_workspace_id = (
            workspace_id if organization_id or workspace_id else self.workspace_id
        )
        dataset = self.optimize.dataset if self.optimize is not None else self.dataset
        if not organization_id and dataset is not None:
            resolved_organization_id = dataset.organization_id
            resolved_workspace_id = dataset.workspace_id

        resolved_actor_user_id = (
            actor_user_id if actor_user_id is not None else self.actor_user_id
        )
        if resolved_actor_user_id is None and self.user_eval_metric is not None:
            resolved_actor_user_id = getattr(self.user_eval_metric, "user_id", None)

        create_kwargs = {
            "eval_class": self.eval_class,
            "eval_template": self.eval_template,
            "config": config,
            "model": model,
            "kb_id": kb_id,
            "runtime_config": runtime_config,
            "organization_id": (
                str(resolved_organization_id) if resolved_organization_id else None
            ),
            "workspace_id": (
                str(resolved_workspace_id) if resolved_workspace_id else None
            ),
            "actor_user_id": (
                str(resolved_actor_user_id)
                if resolved_actor_user_id is not None
                else None
            ),
            "version_number": self.version_number,
            "is_futureagi": self.futureagi_eval,
            "managed_judge_billing": managed_judge_billing,
            "use_working_copy": getattr(self, "use_working_copy", False),
        }
        # Explicit dataset pins must be handed to the engine even while the
        # version-build rollout is off.  The old gate only passed a resolved
        # version for version-copy templates, causing pinned dataset evals to
        # execute the mutable V1/template definition on the legacy path.
        # NativeEvaluationRunner overlays its live pin onto self.eval_template
        # while keeping the metric's selected/charged model, so it must not
        # trigger create_eval_instance's pinned_run model override.
        resolved_version = getattr(self, "_resolved_version", None)
        pinned_version_id = getattr(
            getattr(self, "user_eval_metric", None),
            "pinned_version_id",
            None,
        )
        if (
            not getattr(self, "use_working_copy", False)
            and resolved_version is not None
            and (
                (
                    not isinstance(self, NativeEvaluationRunner)
                    and pinned_version_id is not None
                    and getattr(resolved_version, "id", None) == pinned_version_id
                    and not getattr(resolved_version, "deleted", False)
                )
                or (
                    build_from_version_enabled()
                    and is_template_version_copy(self.eval_template)
                )
            )
        ):
            create_kwargs["resolved_version"] = resolved_version

        sig = inspect.signature(create_eval_instance)
        if not any(
            param.kind == inspect.Parameter.VAR_KEYWORD
            for param in sig.parameters.values()
        ):
            create_kwargs = {
                k: v for k, v in create_kwargs.items() if k in sig.parameters
            }
        instance, criteria = create_eval_instance(**create_kwargs)

        # Preserve side effects that dataset path and format_output read via self
        self.eval_instance = instance
        if criteria:
            self.criteria = criteria

        return instance

    def _prepare_eval_config(self, config, model=ModelChoices.TURING_LARGE.value):
        """Prepare evaluation configuration"""
        effective_config = self._get_effective_eval_config()
        eval_type_id = effective_config.get("eval_type_id")

        if eval_type_id == "CustomCodeEval":
            # Code evals only need the code string — strip everything else.
            # Do NOT fall back to template.criteria: after an instructions
            # update via the API, criteria holds the LLM-prompt text, not
            # Python code, which would produce a silent "skip" result.
            config = {
                "code": effective_config.get("code") or config.get("code", ""),
            }
            return config

        if eval_type_id == "AgentEvaluator":
            # Agent eval — uses Falcon AI AgentLoop for multi-turn reasoning
            config["rule_prompt"] = effective_config.get("rule_prompt")
            config["model"] = model or effective_config.get("model")
            raw_output = effective_config.get("output")
            if self.eval_template.choice_scores and raw_output != "Pass/Fail":
                config["output_type"] = "choices"
            else:
                config["output_type"] = raw_output
            config["choices"] = self.eval_template.choices or (
                list(self.eval_template.choice_scores.keys())
                if self.eval_template.choice_scores
                else []
            )
            config["choice_scores"] = self.eval_template.choice_scores
            # pass_threshold and reverse_output control how the LLM's verdict
            # maps to a pass/fail decision. pass_threshold is stored on the
            # template model; reverse_output lives in the template config.
            config["pass_threshold"] = (
                self.eval_template.pass_threshold
                if self.eval_template.pass_threshold is not None
                else 0.5
            )
            config["reverse_output"] = bool(
                effective_config.get("reverse_output", False)
            )
            config["check_internet"] = effective_config.get("check_internet", False)
            config["knowledge_base_id"] = effective_config.get("knowledge_base_id")
            config["agent_mode"] = effective_config.get("agent_mode", "agent")
            config["tools"] = effective_config.get("tools", {})
            config["knowledge_bases"] = effective_config.get("knowledge_bases", [])
            # data_injection: prefer user's eval metric config (run_config),
            # fall back to the base template config. Normalize to canonical
            # snake_case flags so downstream code never has to re-handle aliases.
            _uem_di = {}
            if self.user_eval_metric and self.user_eval_metric.config:
                _uem_di = self.user_eval_metric.config.get("run_config", {}).get(
                    "data_injection", {}
                ) or self.user_eval_metric.config.get("data_injection", {})
            config["data_injection"] = _di_normalize(
                _uem_di or effective_config.get("data_injection", {})
            )
            config["summary"] = effective_config.get("summary", {"type": "concise"})
            # Pass caller org/workspace context for tool resolution — never a
            # stored template's or stored config's tenant when caller scope is set.
            raw_org_id = getattr(self, "organization_id", _UNSET)
            raw_ws_id = getattr(self, "workspace_id", _UNSET)
            caller_org_id = (
                config.get("organization_id") if raw_org_id is _UNSET else raw_org_id
            )
            caller_ws_id = (
                config.get("workspace_id")
                if raw_org_id is _UNSET and raw_ws_id is _UNSET
                else (None if raw_ws_id is _UNSET else raw_ws_id)
            )
            config["organization_id"] = str(caller_org_id) if caller_org_id else None
            config["workspace_id"] = str(caller_ws_id) if caller_ws_id else None
            if effective_config.get("few_shot_examples"):
                from model_hub.utils.few_shot_examples import (
                    expand_static_few_shot_examples,
                )

                config["few_shot_examples"] = expand_static_few_shot_examples(
                    effective_config.get("few_shot_examples"),
                    organization=caller_org_id
                    or getattr(self.eval_template, "organization", None),
                    workspace_id=(
                        caller_ws_id
                        if caller_org_id is not None or caller_ws_id is not None
                        else getattr(self.eval_template, "workspace_id", None)
                    ),
                )

        elif eval_type_id == "CustomPromptEvaluator":
            config["provider"] = effective_config.get("provider")
            config["rule_prompt"] = effective_config.get("rule_prompt")
            config["system_prompt"] = effective_config.get("system_prompt")
            # If choice_scores are defined, force choices mode
            raw_output = effective_config.get("output")
            if self.eval_template.choice_scores and raw_output != "Pass/Fail":
                config["output_type"] = "choices"
            else:
                config["output_type"] = raw_output
            # Multi-message and few-shot support
            if effective_config.get("messages"):
                config["messages"] = effective_config.get("messages")
            if effective_config.get("few_shot_examples"):
                config["few_shot_examples"] = effective_config.get("few_shot_examples")

            # Resolve model — prefer runtime model over stored config
            raw_model = model or effective_config.get("model")
            futureagi_models = {
                ModelChoices.TURING_LARGE.value,
                ModelChoices.TURING_SMALL.value,
                ModelChoices.TURING_FLASH.value,
            }
            config["model"] = raw_model
            if raw_model in futureagi_models:
                config["api_key"] = None
                config["provider"] = "turing"
            else:
                # External models: use litellm with org API key, sent to the
                # provider the saved credentials belong to.
                raw_org_id = getattr(self, "organization_id", _UNSET)
                raw_ws_id = getattr(self, "workspace_id", _UNSET)
                caller_org_id = (
                    config.get("organization_id")
                    if raw_org_id is _UNSET
                    else raw_org_id
                )
                caller_ws_id = (
                    config.get("workspace_id")
                    if raw_org_id is _UNSET and raw_ws_id is _UNSET
                    else (None if raw_ws_id is _UNSET else raw_ws_id)
                )
                config["api_key"] = self._get_api_key(
                    config["model"],
                    organization_id=caller_org_id,
                    workspace_id=caller_ws_id,
                )
                resolved_model = getattr(self, "_resolved_model", None)
                if resolved_model:
                    config["model"] = resolved_model
                credential_provider = getattr(self, "_credential_provider", None)
                if credential_provider:
                    _log_provider_override(config.get("provider"), credential_provider)
                    config["provider"] = credential_provider

            # Pass agent config flags to evaluator
            config["check_internet"] = effective_config.get("check_internet", False)
            config["multi_choice"] = effective_config.get("multi_choice")
            # Derive choices from choice_scores if not set on template
            config["choices"] = self.eval_template.choices or (
                list(self.eval_template.choice_scores.keys())
                if self.eval_template.choice_scores
                else []
            )
            config["choice_scores"] = self.eval_template.choice_scores
        elif self.user_eval_metric_id == "CustomPromptEvaluator":
            config["system_prompt"] = config.get("system_prompt")
            config["output_type"] = config.get("output")
            config["api_key"] = self._get_api_key(
                config["model"],
                organization_id=config.get("organization_id"),
                workspace_id=config.get("workspace_id"),
            )
            resolved_model = getattr(self, "_resolved_model", None)
            if resolved_model:
                config["model"] = resolved_model
            credential_provider = getattr(self, "_credential_provider", None)
            if credential_provider:
                _log_provider_override(config.get("provider"), credential_provider)
                config["provider"] = credential_provider

        if self.futureagi_eval:
            config = self._prepare_futureagi_config(config=config, model=model)

        return config

    def _get_api_key(self, model, organization_id, workspace_id=None):
        """Get API key for the model (with OpenRouter BYOK fallback when direct key is absent)."""
        from evaluations.engine.instance import _get_credentials_and_model

        try:
            api_key, credential_provider, resolved_model = _get_credentials_and_model(
                model, organization_id=organization_id, workspace_id=workspace_id
            )
        except ValueError as exc:
            if "No API key found for organization" in str(exc):
                raise EvalConfigError(str(exc)) from None
            raise

        self._credential_provider = credential_provider
        self._resolved_model = resolved_model
        return api_key

    def _prepare_futureagi_config(self, config, model=ModelChoices.TURING_LARGE.value):
        """Prepare configuration for FutureAGI evaluation"""
        effective_config = self._get_effective_eval_config()
        config["api_key"] = None
        if self.user_eval_metric:
            config["knowledge_base_id"] = (
                str(self.user_eval_metric.kb_id)
                if self.user_eval_metric.kb_id
                else None
            )
            #  config['knowledge_base_id'] ='232be065-132e-48b1-b207-c52e518dd196'
        if self.eval_template.owner == OwnerChoices.USER.value:
            model = (
                self.eval_template.model
                if self.eval_template and self.eval_template.model
                else model
            )
        llm_model, provider = self._get_futureagi_model_config(model=model)
        config["model"] = llm_model
        config["provider"] = provider

        if (
            self.eval_template
            and effective_config.get("eval_type_id") == "DeterministicEvaluator"
        ):
            if "rule_prompt" not in config:
                config["choices"] = self.eval_template.choices
                config["rule_prompt"] = self.eval_template.criteria
                config["multi_choice"] = self.eval_template.multi_choice
                config["custom_eval"] = effective_config.get("custom_eval", False)

            config["model_type"] = model

            # Pass param_modalities and required_keys for validation
            if "param_modalities" in effective_config:
                config["param_modalities"] = effective_config["param_modalities"]
            if "required_keys" in effective_config:
                config["required_keys"] = effective_config["required_keys"]

        if config.get("criteria"):
            self.criteria = config.pop("criteria")
            return config

        return config

    def _format_response(self, eval_result, partial_input_warning=None):
        """Format evaluation result response"""
        from evaluations.engine.formatting import extract_raw_result

        response = extract_raw_result(eval_result, self.eval_template)
        response["name"] = self.user_eval_metric.name
        response["model"] = ""  # Dataset path doesn't track model used

        # Attach the per-row partial-input warning so the cell payload
        # and the EvalLogger projection (output_metadata.warnings) both
        # carry it. Threaded in as an argument because rows run in
        # parallel — see _process_eval_result.
        if partial_input_warning:
            response.setdefault("warnings", []).append(partial_input_warning)

        return response

    def _handle_error(self, error):
        """Handle evaluation errors"""
        if "matching query does not exist" not in str(error):
            response = {"reason": str(error)}
        else:
            response = {"reason": "Value does not exist."}

        return response, CellStatus.ERROR.value, CellStatus.ERROR.value

    def _handle_api_call_status(self, api_call_log_row, value):
        """Handle API call errors"""
        if value == CellStatus.ERROR.value and api_call_log_row:
            try:
                api_call_log_row.status = APICallStatusChoices.ERROR.value
                api_call_log_row.save(update_fields=["status", "updated_at"])

                refund_config = {"evaluation_id": str(self.user_eval_metric_id)}
                if refund_cost_for_api_call is not None:
                    refund_cost_for_api_call(api_call_log_row, config=refund_config)
            except Exception as e:
                logger.error(f"Error refunding cost for api call: {str(e)}")
        elif value == CellStatus.PASS.value and api_call_log_row:
            try:
                api_call_log_row.status = APICallStatusChoices.SUCCESS.value
                api_call_log_row.save(update_fields=["status", "updated_at"])
            except Exception as e:
                logger.error(f"Error updating success api call status: {str(e)}")

    @fence_http_evaluation_write
    def _create_reason_cell(self, dataset, column, row, response, reason, status):
        """Create or update cell for the reason with evaluation results"""
        if self._http_row_recorded(row) or self._defer_http_result_cell(
            "_create_reason_cell",
            row,
            (dataset, column, row, response, reason, status),
        ):
            return
        # Mirror the _create_cell guard: if the user stopped this eval,
        # let the "User stopped evaluation" marker persist untouched.
        from model_hub.services.experiment_utils import is_user_eval_stopped

        if is_user_eval_stopped(self.user_eval_metric_id):
            return
        cell_data = {
            "dataset": dataset,
            "column": column,
            "row": row,
            "value_infos": json.dumps(response),
            "value": reason,
            "status": status,
        }

        # For evaluation only mode, update existing cell if it exists
        if self.is_only_eval:
            updated = Cell.objects.filter(column=column, row=row).update(
                value=reason,
                value_infos=json.dumps(response),
                status=status,
            )
            if updated:
                return

        # Create new cell
        Cell.objects.update_or_create(
            dataset=dataset,
            column=column,
            row=row,
            defaults={
                "value_infos": cell_data["value_infos"],
                "value": cell_data["value"],
                "status": cell_data["status"],
            },
        )

    @fence_http_evaluation_write
    def _create_tags_cell(self, dataset, column, row, response, tag_values, status):
        """Create or update cell for tags with evaluation results"""
        if self._http_row_recorded(row) or self._defer_http_result_cell(
            "_create_tags_cell",
            row,
            (dataset, column, row, response, tag_values, status),
        ):
            return

        cell_data = {
            "dataset": dataset,
            "column": column,
            "row": row,
            "value_infos": json.dumps(response),
            "value": tag_values,
            "status": status,
        }

        # For evaluation only mode, update existing cell if it exists
        if self.is_only_eval:
            updated = Cell.objects.filter(column=column, row=row).update(
                value=tag_values,
                value_infos=json.dumps(response),
                status=status,
            )
            if updated:
                return
        # Create new cell
        Cell.objects.update_or_create(
            dataset=dataset,
            column=column,
            row=row,
            defaults={
                "value_infos": cell_data["value_infos"],
                "value": cell_data["value"],
                "status": cell_data["status"],
            },
        )

    def _create_tags_column(self, dataset):
        """Create column for tags"""
        column_config = {
            "name": self._get_tags_column_name(),
            "data_type": "array",
            "source": self._get_tags_source(),
            "source_id": self._get_tags_source_id(),
            "dataset": dataset,
        }

        return self._create_or_update_column(dataset, column_config, new_column=True)

    def _get_tags_column_name(self):
        """Get name for tags column"""
        base_name = f"{self.user_eval_metric.name}-tags"
        if self.optimize:
            return f"{self.user_eval_metric.name}-{self.column.name}-tags"
        if self.experiment_dataset:
            return f"{self.user_eval_metric.name}-{self.column.name}-tags"
        return base_name

    def _get_tags_source(self):
        """Get source for tags column"""
        if self.optimize:
            return SourceChoices.OPTIMISATION_EVALUATION_TAGS.value
        if self.experiment_dataset:
            return SourceChoices.EXPERIMENT_EVALUATION_TAGS.value
        return SourceChoices.EVALUATION_TAGS.value

    def _get_tags_source_id(self):
        """Get source ID for tags column"""
        if self.optimize:
            return f"{self.optimize.id}-sourceid-{self.user_eval_metric_id}"
        if self.experiment_dataset:
            return f"{self.experiment_dataset.id}-sourceid-{self.user_eval_metric_id}"
        return str(self.user_eval_metric_id)

    def update_cell(self, row_ids=None):
        """Main method to update cells with evaluation results

        Args:
            row_ids: Optional list of row IDs to process. If None, processes all rows.

        Returns:
            True when the usage limiter declined every row of the run, else
            False: every row processed here was declined and every eval cell
            of the metric holds the usage limit error. For a batch (row_ids)
            this is decided once all cells of the eval column are complete.
        """
        # Use self.dataset which can be set by caller (e.g., for base evaluations
        # where experiment.dataset differs from user_eval_metric.dataset)
        # Falls back to user_eval_metric.dataset if not set
        dataset_to_use = self.dataset if self.dataset else self.user_eval_metric.dataset
        dataset = Dataset.objects.select_related("organization", "workspace").get(
            id=dataset_to_use.id
        )
        column_config = self._get_column_config(dataset)
        # When processing a specific batch (row_ids provided), pass new_column=True to prevent
        # resetting ALL cells in the column. The cell reset in _create_or_update_column is
        # intended for re-running a full evaluation, not for batch processing where we want
        # to preserve previously processed rows.
        column = self._create_or_update_column(
            dataset, column_config, new_column=bool(row_ids)
        )

        # Filter rows based on row_ids if provided
        # Use select_related for dataset to avoid N+1 queries when accessing row.dataset
        rows_query = Row.objects.filter(
            dataset_id=dataset_to_use.id, deleted=False
        ).select_related("dataset")
        if row_ids:
            rows_query = rows_query.filter(id__in=row_ids)
        rows = rows_query.order_by("order")

        cell_data = {
            "value_infos": json.dumps({}),
            "value": "",
            "status": CellStatus.RUNNING.value,
        }

        http_context = (getattr(self, "source_configs", None) or {}).get("http_context")
        with http_evaluation_write(http_context):
            if http_context is not None and row_ids:
                from model_hub.services.http_run_recording import (
                    recorded_http_evaluation_rows,
                )

                # A repeated delivery skips recorded rows: reset, their cells
                # would stay Running.
                rows = rows.exclude(
                    id__in=recorded_http_evaluation_rows(
                        http_context, self.user_eval_metric_id, row_ids
                    )
                )
            bulk_update_or_create_cells(
                rows.values_list("id", flat=True),
                column.id,
                dataset.id,
                cell_data,
                preserve_existing_value=True,
            )
        mappings = self.user_eval_metric.config.get("mapping")

        # Rows the usage limiter declined; the row threads add to it.
        self._usage_declined_row_ids: set[str] = set()
        self.usage_scope = scheduled_activity()
        self.usage_column_id = column.id

        # Increase max_workers for more parallelism
        success = 0
        fail = 0

        # Wrap function with OTel context propagation for thread safety
        wrapped_process_and_create_cell = wrap_for_thread(self._process_and_create_cell)

        with ThreadPoolExecutor(max_workers=5) as executor:
            # Map futures to rows so we can update cell status on failure
            future_to_row = {}
            for row in rows:
                if not self.cancel_event:
                    future = executor.submit(
                        wrapped_process_and_create_cell, row, mappings, dataset, column
                    )
                    future_to_row[future] = row
                else:
                    logger.info(
                        f"Evaluation for {self.user_eval_metric.id} was cancelled."
                    )
                    break

            # If the user pressed Stop on this eval, don't overwrite the
            # stopped marker with generic "Please rerun" error cells.
            try:
                from tfc.utils.distributed_state import evaluation_tracker

                _cancel_requested = evaluation_tracker.should_cancel(
                    self.user_eval_metric.id
                )
            except Exception:
                _cancel_requested = False

            # Process results as they complete
            for future in as_completed(future_to_row):
                try:
                    future.result()
                    success += 1
                except Exception as e:  # noqa: BLE001 - a failed row marks its cell errored; class only
                    logger.error(
                        "eval_row_future_failed",
                        error_type=type(e).__name__,
                        exception_traceback=sanitized_exception_traceback(e),
                    )
                    fail += 1
                    if _cancel_requested:
                        # User stopped this eval — leave the "Evaluation
                        # stopped by user" cells (set by mark_eval_cells_stopped)
                        # in place instead of overwriting them.
                        continue
                    # CRITICAL FIX: Update cell to ERROR status when processing fails.
                    # Without this, cells stay in RUNNING status forever, blocking
                    # experiment completion.
                    row = future_to_row[future]
                    try:
                        error_msg = _failed_row_reason(e)
                        error_value = {
                            "error": error_msg,
                            "reason": error_msg,
                            "debug_info": (
                                f"Evaluation failed for row {row.id}. "
                                "Check: 1) Input column mappings are correct and have values, "
                                "2) Eval template configuration is valid, "
                                "3) API keys for external services are configured. "
                                f"Error: {error_msg}"
                            ),
                        }
                        from model_hub.utils.eval_cell_status import (
                            merge_error_value_infos,
                            prior_score_value,
                        )

                        existing_cell = Cell.objects.filter(
                            column=column, row=row, dataset=dataset, deleted=False
                        ).first()
                        preserved = (
                            prior_score_value(existing_cell)
                            if existing_cell is not None
                            else None
                        )
                        if preserved is not None and existing_cell is not None:
                            merged_infos = merge_error_value_infos(
                                existing_cell.value_infos,
                                error_value,
                                preserved_value=preserved,
                            )
                            Cell.objects.filter(id=existing_cell.id).update(
                                status=CellStatus.ERROR.value,
                                value=preserved,
                                value_infos=merged_infos,
                            )
                        else:
                            Cell.objects.filter(
                                column=column, row=row, dataset=dataset, deleted=False
                            ).update(
                                status=CellStatus.ERROR.value,
                                value=json.dumps(error_value),
                                value_infos=json.dumps(error_value),
                            )
                        # Also update reason cell to ERROR. Always-on for
                        # experiments; respect legacy flag for datasets.
                        if (
                            bool(self.experiment_dataset)
                            or self.user_eval_metric.config.get("reason_column")
                        ) and not self.optimize:
                            reason_column_name = f"{self.user_eval_metric.name}-reason"
                            reason_column = self._create_reason_column(
                                dataset, reason_column_name
                            )
                            if reason_column is not None:
                                refusal = input_too_large_refusal(e)
                                if refusal is not None:
                                    reason_text = str(refusal)
                                elif error_msg:
                                    reason_text = error_msg
                                else:
                                    reason_text = "No reasoning available. Please rerun the evaluation."
                                self._create_reason_cell(
                                    dataset,
                                    reason_column,
                                    row,
                                    {"reason": reason_text},
                                    reason_text,
                                    CellStatus.ERROR.value,
                                )
                        with http_evaluation_write(http_context):
                            self._record_http_evaluation(
                                row, error_value, None, CellStatus.ERROR.value
                            )
                    except Exception as cell_error:
                        logger.error(f"Failed to update cell to ERROR: {cell_error}")

        # Only track and update column status if processing all rows
        # For batch processing, status will be checked after each batch
        all_rows_declined = False
        if not row_ids:
            source = (
                MixpanelSources.OPTIMIZE.value
                if self.optimize
                else (
                    MixpanelSources.EXPERIMENT.value
                    if self.experiment_dataset
                    else MixpanelSources.DATASET.value
                )
            )
            exp = None
            if self.experiment_dataset:
                exp = self.experiment_dataset.experiment
            properties = get_mixpanel_properties(
                org=self.user_eval_metric.organization,
                eval=self.user_eval_metric,
                dataset=self.user_eval_metric.dataset,
                experiment=exp,
                source=source,
                count=success,
                failed=fail,
            )
            track_mixpanel_event(MixpanelEvents.EVAL_RUN_COMPLETED.value, properties)

            col_status, total_cells, passed_cells, error_cells = (
                _resolve_column_completion_status(column, dataset)
            )
            column.status = col_status
            column.save(update_fields=["status"])
            # True when the usage limiter declined every row of the run.
            declined = len(self._usage_declined_row_ids)
            all_rows_declined = (
                bool(future_to_row)
                and declined == len(future_to_row)
                and self._all_eval_cells_declined(dataset)
            )
            # A run in which every eval cell of the metric failed, for any
            # reason, ends FAILED too.
            all_rows_declined = all_rows_declined or (
                bool(future_to_row) and self._all_eval_cells_failed(dataset)
            )
        else:
            # For batch processing, check if all cells are complete after processing this batch
            # True when the usage limiter declined every row of this batch.
            declined = len(self._usage_declined_row_ids)
            batch_declined = bool(future_to_row) and declined == len(future_to_row)
            all_rows_declined = self._check_and_update_eval_status(
                column.id, batch_declined=batch_declined
            )
        return all_rows_declined

    def _all_eval_cells_declined(self, dataset):
        """True when every active eval result cell of this metric in ``dataset``
        holds the usage limit error.

        An experiment has one eval column per output column and a batch run
        has one runner per batch, so the cells are the record of the rest of
        the run. Reason columns share the source_id suffix and are left out.
        """
        cells = self._metric_eval_cells(dataset)
        # A result or a running row settles it without reading every cell.
        if cells.exclude(status=CellStatus.ERROR.value).exists():
            return False
        value_infos_list = list(cells.values_list("value_infos", flat=True))
        if not value_infos_list:
            return False
        return all(
            _holds_usage_limit_error(value_infos) for value_infos in value_infos_list
        )

    def _all_eval_cells_failed(self, dataset):
        """True when this metric has eval result cells in ``dataset`` and
        every one of them failed.

        Such a run has no usable score, so it ends FAILED, not COMPLETED; each
        cell holds the reason.
        """
        cells = self._metric_eval_cells(dataset)
        return (
            cells.exists() and not cells.exclude(status=CellStatus.ERROR.value).exists()
        )

    def _metric_eval_cells(self, dataset):
        """This metric's active eval result cells in ``dataset``, across its
        dataset, experiment and optimisation eval columns. Reason columns share
        the source_id suffix and are left out."""
        metric_id = str(self.user_eval_metric_id)
        suffix = f"-sourceid-{metric_id}"
        eval_column_ids = [
            col_id
            for col_id, source, source_id in Column.objects.filter(
                dataset=dataset,
                deleted=False,
                source__in=[
                    SourceChoices.EVALUATION.value,
                    SourceChoices.EXPERIMENT_EVALUATION.value,
                    SourceChoices.OPTIMISATION_EVALUATION.value,
                ],
            ).values_list("id", "source", "source_id")
            if (
                source == SourceChoices.EVALUATION.value
                and str(source_id or "") == metric_id
            )
            or (
                source
                in (
                    SourceChoices.EXPERIMENT_EVALUATION.value,
                    SourceChoices.OPTIMISATION_EVALUATION.value,
                )
                and str(source_id or "").endswith(suffix)
            )
        ]
        if not eval_column_ids:
            return Cell.objects.none()
        return Cell.objects.filter(
            dataset=dataset,
            column_id__in=eval_column_ids,
            deleted=False,
            row__deleted=False,
        )

    def _stopped_before_call(self, dataset, column, row):
        """A row still queued when its experiment or eval is stopped is not sent."""
        experiment_id = (getattr(self, "source_configs", None) or {}).get(
            "experiment_id"
        )
        if not experiment_id:
            return self._run_stopped()
        from model_hub.services.experiment_utils import is_experiment_cancelled

        if not is_experiment_cancelled(uuid.UUID(str(experiment_id))):
            return False
        message = "Experiment stopped"
        Cell.objects.filter(
            dataset=dataset,
            column=column,
            row=row,
            deleted=False,
            status=CellStatus.RUNNING.value,
        ).update(
            status=CellStatus.ERROR.value,
            value=message,
            value_infos=json.dumps({"reason": message}),
        )
        return True

    @evaluation_connection_budget
    def _process_and_create_cell(self, row, mappings, dataset, column):
        """Process a single row and create its cell"""
        token = None
        try:
            close_old_connections()
            context = (getattr(self, "source_configs", None) or {}).get("http_context")
            with http_evaluation_write(context):
                if self._http_row_recorded(row):
                    return
                if self._stopped_before_call(dataset, column, row):
                    return
            if context is not None:
                token = _http_result_cells.set((self, row.pk, []))
            with engine_group("eval_column", self.user_eval_metric_id):
                response, status, value = self._process_eval_result(row, mappings)
            self._create_cell(dataset, column, row, response, value, status)
        except Exception as e:
            logger.error(
                "eval_row_processing_failed",
                row_id=str(row.id),
                error_type=type(e).__name__,
                exception_traceback=sanitized_exception_traceback(e),
            )
            raise e
        finally:
            if token is not None:
                _http_result_cells.reset(token)
            close_old_connections()

    def prepare_selected_row_column(self):
        """Prepare once before row workers, without resetting other rows."""
        self.load_user_eval_metric()
        if self.column is None:
            self.column = self._create_or_update_column(
                self.dataset, self._get_column_config(self.dataset)
            )
        # Reasons must use the persisted score column, including on a first run.
        self.replace_column_id = self.column.id

    def run_evaluation_for_row(self, row_id):
        """Run evaluation for a specific row.

        Returns True when the usage limiter declined the row, else False. A row
        of a stopped evaluation is not evaluated and returns False.
        """
        try:
            close_old_connections()
            # Load the user eval metric and related data
            self.load_user_eval_metric()
            if self._run_stopped():
                return False

            # Use self.dataset which can be set by caller (e.g., for base evaluations)
            dataset_to_use = (
                self.dataset if self.dataset else self.user_eval_metric.dataset
            )

            # Fetch the specific row
            row = Row.objects.get(
                id=row_id, dataset_id=dataset_to_use.id, deleted=False
            )

            # Get the column configuration
            dataset = Dataset.objects.get(id=dataset_to_use.id)
            column = self.column

            # Get the mappings from the user eval metric config
            mappings = self.user_eval_metric.config.get("mapping")

            # Rows the usage limiter declined; _process_eval_result adds to it.
            self._usage_declined_row_ids = set()

            # Process the evaluation result for the specific row
            with engine_group("eval_column", self.user_eval_metric_id):
                response, status, value = self._process_eval_result(row, mappings)
            self._create_cell(dataset, column, row, response, value, status)
            return str(row.id) in self._usage_declined_row_ids

        except ObjectDoesNotExist:
            raise ValueError("Row or UserEvalMetric not found.")  # noqa: B904
        except Exception as e:
            raise e
        finally:
            close_old_connections()

    def _check_and_update_eval_status(self, column_id, batch_declined=False):
        """Check if all cells are complete (pass/error) and update column/user_eval_metric status

        Args:
            batch_declined: True when the usage limiter declined every row of
                the batch just processed.

        Returns:
            True when the run ends with every row declined (``batch_declined``
            and every eval cell of the metric holds the usage limit error) or
            with every eval cell of the metric failed. The metric is then
            FAILED instead of COMPLETED.
        """
        from django.db.models import Count, Q

        all_rows_declined = False
        try:
            # Use self.dataset which can be set by caller (e.g., for base evaluations)
            dataset_to_use = (
                self.dataset if self.dataset else self.user_eval_metric.dataset
            )
            dataset = Dataset.objects.get(id=dataset_to_use.id)
            column = Column.objects.get(id=column_id)

            # Single aggregation query to get all counts at once
            counts = Cell.objects.filter(
                column=column, dataset=dataset, deleted=False, row__deleted=False
            ).aggregate(
                total=Count("id"),
                passed=Count("id", filter=Q(status=CellStatus.PASS.value)),
                error=Count("id", filter=Q(status=CellStatus.ERROR.value)),
            )

            total_cells = counts["total"]
            if total_cells == 0:
                return False

            # Count cells that are complete (pass or error)
            completed_cells = counts["passed"] + counts["error"]

            # If all cells are complete, update column and user_eval_metric status
            if completed_cells == total_cells:
                all_rows_declined = (
                    batch_declined
                    and counts["error"] == total_cells
                    and self._all_eval_cells_declined(dataset)
                )
                # A run in which every eval cell of the metric failed, for
                # any reason, ends FAILED too.
                all_rows_declined = all_rows_declined or (
                    counts["error"] == total_cells
                    and self._all_eval_cells_failed(dataset)
                )
                if total_cells > 0 and counts["error"] == total_cells:
                    column.status = StatusType.FAILED.value
                elif total_cells > 0 and counts["error"] > 0:
                    column.status = StatusType.PARTIAL_COMPLETED.value
                else:
                    column.status = StatusType.COMPLETED.value
                column.save(update_fields=["status"])

                # FIX: Trigger experiment status cascade when eval column completes.
                # This ensures experiment_dataset and experiment status are updated
                # after all eval columns finish processing.
                if self.experiment_dataset:
                    from model_hub.views.experiment_runner import (
                        check_and_update_experiment_dataset_status,
                    )

                    try:
                        check_and_update_experiment_dataset_status(
                            self.experiment_dataset.id
                        )
                    except Exception as cascade_error:
                        logger.exception(
                            f"Error cascading experiment status after eval complete: {cascade_error}"
                        )

                if not self.cancel_event and not self._run_stopped():
                    # A run whose every row the usage limiter declined, or
                    # whose every eval cell failed, ends FAILED; each cell
                    # holds the reason.
                    final_status = (
                        StatusType.FAILED.value
                        if all_rows_declined
                        else StatusType.COMPLETED.value
                    )
                    if all_rows_declined:
                        logger.warning(
                            "evaluation_run_usage_declined",
                            eval_id=str(self.user_eval_metric_id),
                        )
                    self._write_final_status(final_status)
                    logger.info(
                        f"Eval Metric Status Updated {self.user_eval_metric.id} ----------"
                    )

                    # Track event
                    source = (
                        MixpanelSources.OPTIMIZE.value
                        if self.optimize
                        else (
                            MixpanelSources.EXPERIMENT.value
                            if self.experiment_dataset
                            else MixpanelSources.DATASET.value
                        )
                    )
                    exp = None
                    if self.experiment_dataset:
                        exp = self.experiment_dataset.experiment

                    # Use pre-computed counts from aggregation
                    success = counts["passed"]
                    fail = counts["error"]

                    properties = get_mixpanel_properties(
                        org=self.user_eval_metric.organization,
                        eval=self.user_eval_metric,
                        dataset=self.user_eval_metric.dataset,
                        experiment=exp,
                        source=source,
                        count=success,
                        failed=fail,
                    )
                    track_mixpanel_event(
                        MixpanelEvents.EVAL_RUN_COMPLETED.value, properties
                    )
        except Exception as e:
            logger.exception(f"Error checking eval status: {str(e)}")
        return all_rows_declined

    @fence_http_evaluation_write
    def _mark_http_evaluation_error(self, row_ids, response, *, running_only=False):
        """Write errors only to unrecorded rows of this source admission."""
        from model_hub.services.http_experiment_source import (
            _http_execution,
            _http_rows,
        )

        context = (getattr(self, "source_configs", None) or {}).get("http_context")
        if context is None:
            return
        _, _, source, snapshot, _ = _http_execution(
            context["experiment_id"], context["source_id"], context["admission_id"]
        )
        selected = set(map(str, row_ids)) if row_ids is not None else None
        column = self._create_or_update_column(
            self.dataset, self._get_column_config(self.dataset), new_column=True
        )
        running_rows = (
            set(
                Cell.objects.filter(
                    dataset=self.dataset,
                    column=column,
                    deleted=False,
                    status=CellStatus.RUNNING.value,
                ).values_list("row_id", flat=True)
            )
            if running_only
            else None
        )
        for link in _http_rows(snapshot, source):
            if selected is not None and str(link.snapshot_row_id) not in selected:
                continue
            if running_rows is not None and link.snapshot_row_id not in running_rows:
                continue
            self._create_cell(
                self.dataset,
                column,
                link.snapshot_row,
                response,
                response["reason"],
                CellStatus.ERROR.value,
            )

    def run_prompt(self, row_ids=None):
        """Run the evaluation based on mapped parameters and save the output

        Args:
            row_ids: Optional list of row IDs to process. If None, processes all rows.
        """
        logger.info(" ----- INSIDE EvaluationRunner : function run_prompt -----")
        try:
            self.load_user_eval_metric()
            if self._run_stopped():
                return

            from sdk.utils.helpers import _get_api_call_type

            check_usage: Any = None
            try:
                from ee.usage.services.metering import check_usage as _check_usage

                check_usage = _check_usage
            except ImportError:
                pass

            org_id = str(
                self.organization_id
                or getattr(self.user_eval_metric, "organization_id", "")
                or (
                    self.user_eval_metric.organization.id
                    if self.user_eval_metric
                    else ""
                )
            )
            column_model = (
                getattr(self.user_eval_metric, "model", None)
                or ModelChoices.TURING_LARGE.value
            )
            # Can only remove the Jev label from what the column gives.
            api_call_type = _without_unconfigured_jev_label(
                _get_api_call_type(column_model),
                column_model,
                getattr(self.user_eval_metric, "template", None),
                getattr(self.user_eval_metric, "config", None),
            )
            if check_usage is not None:
                usage_check = check_usage(org_id, api_call_type)
                if not usage_check.allowed:
                    self.user_eval_metric.status = StatusType.FAILED.value
                    UserEvalMetric.objects.filter(id=self.user_eval_metric_id).update(
                        status=StatusType.FAILED.value
                    )
                    from model_hub.tasks.user_evaluation import (
                        _mark_cells_usage_limit_error,
                    )

                    _mark_cells_usage_limit_error(self.user_eval_metric, usage_check)
                    record_usage_limit_denial(org_id, usage_check)
                    raise EvalUsageRefused.from_check(usage_check)

            all_rows_declined = self.update_cell(row_ids=row_ids) is True
            logger.info(
                f"run_prompt [update_cell done] self.cancel_event: {self.cancel_event} ----------"
            )
            # For batch runs (row_ids is not None), _check_and_update_eval_status
            # writes the terminal metric status once every cell has completed;
            # writing here would mark non-final batches COMPLETED early or
            # overwrite a terminal FAILED status when tasks finish out of order.
            if not self.cancel_event and row_ids is None and not self._run_stopped():
                # A run whose every row the usage limiter declined, or whose
                # every eval cell failed, ends FAILED; each cell holds the
                # reason (for a declined row, the plan message and usage code).
                final_status = (
                    StatusType.FAILED.value
                    if all_rows_declined
                    else StatusType.COMPLETED.value
                )
                if all_rows_declined:
                    logger.warning(
                        "evaluation_run_all_rows_failed",
                        eval_id=str(self.user_eval_metric_id),
                    )
                    # Keep the usage-specific event for log-based alerts when
                    # the usage limiter declined rows of this run.
                    declined_rows = len(
                        getattr(self, "_usage_declined_row_ids", None) or ()
                    )
                    if declined_rows:
                        logger.warning(
                            "evaluation_run_usage_declined",
                            eval_id=str(self.user_eval_metric_id),
                            declined_rows=declined_rows,
                        )
                self._write_final_status(final_status)
                logger.info(
                    f"Eval Metric Status Updated {self.user_eval_metric.id} ----------"
                )
        except Exception as e:
            logger.error(
                "Exception in run_prompt",
                error_type=type(e).__name__,
                exception_traceback=sanitized_exception_traceback(e),
            )
            if self._user_requested_stop():
                # Raising makes the task retry, and by then the stop request is
                # cleared: the retry would evaluate the stopped rows.
                self._run_stopped()
                return
            self.user_eval_metric.status = StatusType.ERROR.value
            UserEvalMetric.objects.filter(id=self.user_eval_metric_id).update(
                status=StatusType.ERROR.value
            )
            # Flip any still-running cells (+ their paired reason cells) to
            # ERROR so the UI doesn't leave a loading skeleton behind when
            # the runner crashes before per-row error handlers get a chance.
            from model_hub.utils.eval_cell_status import mark_eval_cells_stopped

            mark_eval_cells_stopped(self.user_eval_metric, reason=_failed_row_reason(e))
            logger.info(
                f"USER EVAL METRIC ERROR UPDATED self.user_eval_metric {self.user_eval_metric.id} ----------"
            )
            raise e
        finally:
            try:
                # Close all database connections properly
                from django.db import connections

                for conn in connections.all():
                    conn.close()
            except Exception as e:
                logger.error(f"Error closing database connections: {e}")

    def _get_futureagi_model_config(
        self, eval_template=None, model=ModelChoices.TURING_LARGE.value
    ) -> tuple[str, str]:
        """
        Get model and provider configuration for FutureAGI evals.

        Returns:
            tuple[str, str]: A tuple containing (model, provider)
        """
        futureagi_model_configs = {
            ModelChoices.TURING_LARGE.value: ModelConfigs.TURING_LARGE,
            ModelChoices.TURING_SMALL.value: ModelConfigs.TURING_SMALL,
            ModelChoices.TURING_FLASH.value: ModelConfigs.TURING_FLASH,
            ModelChoices.PROTECT.value: ModelConfigs.PROTECT,
            ModelChoices.PROTECT_FLASH.value: ModelConfigs.PROTECT_FLASH,
        }

        cfg = futureagi_model_configs.get(model, ModelConfigs.TURING_LARGE)

        return cfg.model_name, cfg.provider


class NativeEvaluationRunner(EvaluationRunner):
    """One native row, exact version and immutable input/output values.

    The existing evaluator engine, billing admission and classic result writers
    are reused. No update_cell() call or mutable row/column reset occurs here.
    """

    _native_preview = False
    # The ``evaluator_version_id`` this run's scores carry: a saved version's id
    # or the fingerprint of the evaluator's own definition.
    _native_version_id = ""

    def __init__(
        self,
        *,
        dataset,
        run,
        binding,
        pin,
        output_column_id=None,
        native_guard=None,
        native_outcome=None,
    ):
        from copy import copy

        from model_hub.services.experiment_run_writes import RunWriteError
        from model_hub.services.native_run_binding import (
            native_evaluator_pins,
            native_workspace,
        )
        from model_hub.services.recorded_evaluators import (
            pins_definition,
            recorded_definition,
        )

        self._native_http_eval = (
            run.task_kind == "external"
            and run.metadata["native_identity"].get("execution_mode") == "eval_only"
        )
        self._native_row_ids: list[Any] = []
        if self._native_http_eval:
            from model_hub.services.native_run_recording import stored_evaluation_write

            def native_guard():
                return stored_evaluation_write(
                    dataset, run, row_ids=self._native_row_ids, pin=pin
                )

        self._native_guard = native_guard
        self._native_outcome = native_outcome
        self._native_graph = output_column_id is not None
        graph_output = None
        if output_column_id is not None:
            plan = run.metadata.get("native_identity", {}).get("graph_plan", {})
            if str(output_column_id) not in plan.get("terminal_column_ids", []):
                raise RunWriteError(
                    "Evaluator output is outside the pinned graph terminals"
                )
            graph_output = next(
                (
                    entry
                    for entry in plan["output_columns"]
                    if entry["id"] == str(output_column_id)
                ),
                None,
            )
            column = Column.no_workspace_objects.filter(
                pk=output_column_id,
                dataset_id=binding.snapshot.snapshot_dataset_id,
                deleted=False,
                experiments_dataset_column=binding.variant,
            ).first()
            if column is None or graph_output is None:
                raise RunWriteError("Pinned graph evaluator output is unavailable")
            binding = copy(binding)
            binding.output_column = column
        if pin not in run.evaluator_versions or not pin.get("definition_hash"):
            raise RunWriteError("native evaluator requires an exact definition pin")
        scope = native_workspace(
            dataset, run.metadata["native_identity"].get("authorization_workspace_id")
        )
        metric = UserEvalMetric.no_workspace_objects.select_related("template").get(
            pk=pin["metric_id"], deleted=False
        )
        native_evaluator_pins(
            [metric],
            dataset,
            binding.snapshot,
            pinned=[pin],
            workspace=scope,
            check_definition=run.completed_at is None,
        )
        # A pin on the evaluator's own definition (a built-in one) has no row.
        version = (
            recorded_definition(metric.template, pin)
            if pins_definition(pin)
            else EvalTemplateVersion.no_workspace_objects.get(
                pk=pin["evaluator_version_id"], deleted=False
            )
        )
        # Admission records the template default when the metric pins nothing
        # (or its pin was deleted). Only the metric's own live pin runs as a
        # version; otherwise the engine gets no number and the run runs the
        # current definition (the overlay below is for a live pin only). The
        # recorded version still stamps the run either way.
        # Runs admitted before admission recorded it fall back to the metric's
        # pin as it is now.
        self._native_live_pin = (
            bool(pin["explicit_pin"])
            if "explicit_pin" in pin
            else str(metric.pinned_version_id) == str(pin["evaluator_version_id"])
        ) and not version.deleted
        # Output labels/types are input interpretation too, not live row data.
        self.column = copy(binding.output_column)
        identity = run.metadata["native_identity"]
        self.column.name = identity.get("output_column_name", self.column.name)
        self.column.data_type = identity.get(
            "output_column_type", self.column.data_type
        )
        if graph_output is not None:
            self.column.name = graph_output["name"]
            self.column.data_type = graph_output["data_type"]
        self._initialize_native_definition(
            metric,
            version,
            binding.snapshot.snapshot_dataset,
            self.column,
            scope,
            experiment_dataset=binding.variant,
            source_configs={
                "experiment_id": str(run.experiment_id),
                "run_id": str(run.id),
            },
        )
        self._native_pin = dict(pin)
        # The source dataset's column id of each snapshot column, as the
        # snapshot recorded them when it copied the dataset.
        self._native_source_column_ids = {
            str(snapshot_id): str(source_id)
            for source_id, snapshot_id in (binding.snapshot.column_map or {}).items()
        }

    @classmethod
    def for_preview(cls, *, dataset, metric, version, column, workspace):
        """An unsaved binding with native policy and a response destination."""
        self = cls.__new__(cls)
        self._native_preview = True
        self._native_http_eval = self._native_graph = False
        self._native_guard = self._native_outcome = None
        self._native_source_column_ids = {}
        self._native_live_pin = metric.pinned_version_id == version.id
        self._initialize_native_definition(
            metric,
            version,
            dataset,
            column,
            workspace,
            source_configs={"preview": "experiment"},
        )
        return self

    def _initialize_native_definition(
        self,
        metric,
        version,
        dataset,
        column,
        scope,
        *,
        experiment_dataset=None,
        source_configs=None,
    ):
        from copy import copy, deepcopy

        from model_hub.services.recorded_evaluators import is_definition

        self._native_version_id = str(version.id)
        # Usage records name saved versions only, as on the classic path.
        saved_version = None if is_definition(version) else version
        super().__init__(
            metric.id,
            experiment_dataset=experiment_dataset,
            column=column,
            format_output=True,
            source="experiment",
            source_id=str(metric.template_id),
            source_configs={
                **(source_configs or {}),
                **(
                    {
                        "version_id": str(version.id),
                        "version_number": version.version_number,
                    }
                    if saved_version is not None
                    else {}
                ),
            },
            organization_id=dataset.organization_id,
            workspace_id=scope.pk if scope else None,
            version_number=version.version_number if self._native_live_pin else None,
        )
        self.user_eval_metric = copy(metric)
        self.user_eval_metric.config = deepcopy(metric.config or {})
        self.dataset = dataset
        self._native_workspace = scope
        self._resolved_version = saved_version
        self.eval_template = copy(metric.template)
        self.eval_template.config = deepcopy(metric.template.config or {})
        if self._native_live_pin:
            self.eval_template.config.update(deepcopy(version.config_snapshot or {}))
            self.eval_template.criteria = version.criteria
            for field in (
                "output_type_normalized",
                "pass_threshold",
                "choice_scores",
                "error_localizer_enabled",
                "eval_tags",
            ):
                value = getattr(version, field, None)
                if value is not None:
                    setattr(self.eval_template, field, deepcopy(value))
        self.user_eval_metric.template = self.eval_template
        self.replace_column_id = self.column.id
        self.futureagi_eval = (
            self.eval_template.config.get("eval_type_id") in FUTUREAGI_EVAL_TYPES
        )

    def _process_eval_result(self, row, mappings, *, selected_row=False):
        """A composite has no evaluator class: its children are scored instead."""
        if getattr(self.eval_template, "template_type", None) != "composite":
            return super()._process_eval_result(
                row, mappings, selected_row=selected_row
            )
        return self._process_composite_result(row, mappings)

    def _process_composite_result(self, row, mappings):
        """Score a composite's children on this row's immutable values.

        The caller writes the result cell and the outcome, as for one evaluator.
        No usage step is passed: this activity runs every trial of the row, and
        a step that names only the row would bill the first trial alone.
        """
        from model_hub.services.composite_weights import metric_weight_overrides
        from model_hub.tasks.composite_runner import CompositeEvaluationRunner

        metric = self.user_eval_metric
        assert metric is not None
        keys, values = self._prepare_mapping_data(row, mappings)
        composite = CompositeEvaluationRunner(
            self.user_eval_metric_id,
            source="experiment",
            source_id=self.source_id,
            source_configs=self.source_configs,
            metric=metric,
            workspace=self._native_workspace,
        )
        outcome = composite.score_mapping(
            composite._decode_mapping(dict(zip(keys, values, strict=True))),
            metric_weight_overrides(metric),
            row_source=lambda *, is_mapped: deepcopy(self._native_row_context),
        )
        reason = composite.reason_text(outcome)
        response = {**composite.value_infos(outcome), "reason": reason}
        if composite.all_children_failed(outcome):
            return response, CellStatus.ERROR.value, CellStatus.ERROR.value
        # Without an aggregate the cell carries the summary, as in a dataset.
        value = (
            outcome.summary or ""
            if outcome.aggregate_score is None
            else round(outcome.aggregate_score, 4)
        )
        reason_column = self._create_reason_column(
            self.dataset, f"{metric.name}-reason"
        )
        if reason_column is not None:
            self._create_reason_cell(
                self.dataset,
                reason_column,
                row,
                {"reason": reason},
                reason,
                CellStatus.PASS.value,
            )
        return response, CellStatus.PASS.value, value

    def _preview_diagnostics(self, log, value, response, mappings):
        if log is None:
            response["metadata"] = {
                **_metadata_dict(response.get("metadata")),
                "diagnostics": {
                    "status": "unavailable",
                    "reason": "evaluation_log_unavailable",
                },
            }
            return
        from model_hub.tasks.user_evaluation import (
            trigger_error_localization_for_playground,
        )

        assert self.eval_template is not None
        assert self.user_eval_metric is not None
        keys, values = self._prepare_mapping_data(None, mappings)
        trigger_error_localization_for_playground(
            eval_template=self.eval_template,
            log=log,
            value=value,
            mapping=dict(zip(keys, values, strict=True)),
            eval_explanation=response.get("reason"),
            eval_config=self.user_eval_metric.config,
        )

    def _preview_response(self, response, value, outcome):
        from model_hub.views.utils.evals import _canonical_playground_output

        result = _canonical_playground_output(
            value, response, self.eval_template, getattr(self, "_native_log", None)
        )
        result["model"] = self._charged_model()
        result["metadata"] = {
            **_metadata_dict(result.get("metadata")),
            "assessment": outcome,
        }
        result["reason"] = outcome.get("explanation") or result.get("reason")
        return result

    def _native_graph_scope(self):
        from contextlib import nullcontext

        return self._native_guard() if self._native_guard is not None else nullcontext()

    def get_few_shot_examples(self, mapping, required_field=None):
        """Few-shot examples from this experiment's and its dataset's feedback.

        Feedback saved on the experiment is stored under the snapshot's column
        ids; feedback saved on the source dataset's evaluation is stored under
        the dataset's own column ids, the keys a dataset run of that evaluation
        reads. The experiment reads both, each through the same run scope.
        """
        examples = super().get_few_shot_examples(mapping, required_field)
        source_ids = getattr(self, "_native_source_column_ids", None) or {}
        fields = list(required_field or [])
        source_fields = [source_ids.get(str(field), field) for field in fields]
        if source_fields == fields:
            return examples
        dataset_examples = super().get_few_shot_examples(mapping, source_fields)
        if any(hasattr(part, "calibration") for part in (examples, dataset_examples)):
            from model_hub.services.eval_calibration import joined_few_shots

            return joined_few_shots(examples, dataset_examples)
        if not examples or not dataset_examples:
            return examples or dataset_examples
        # Both lists open with the same instruction block; keep it once.
        return list(examples) + list(dataset_examples[1:])

    def _create_reason_cell(self, dataset, column, row, response, value, status):
        if self._native_graph:
            # Intermediate evaluator output is not a result. The strict final
            # writer commits result/reason and actual score checkpoint together.
            return
        with self._native_graph_scope():
            return super()._create_reason_cell(
                dataset, column, row, response, value, status
            )

    def _create_cell(self, dataset, column, row, response, value, status):
        if not self._native_graph and not self._native_http_eval:
            with self._native_graph_scope():
                return super()._create_cell(
                    dataset, column, row, response, value, status
                )
        from model_hub.services.experiment_run_writes import RunWriteError
        from model_hub.services.experiment_utils import is_user_eval_stopped
        from tfc.temporal.experiments.run_policy import experiment_write_lock

        # An evaluator call already sent when the experiment is stopped was
        # paid for: its result is saved, as for a prompt row.
        with (
            self._native_graph_scope(),
            experiment_write_lock(self.source_configs["experiment_id"]),
        ):
            if is_user_eval_stopped(self.user_eval_metric_id):
                raise RunWriteError(
                    "Native evaluator stopped before result persistence"
                )
            from model_hub.services.rescore_preview import (
                merge_previous_scores_into_value_infos,
            )

            existing_native_cell = (
                Cell.no_workspace_objects.filter(
                    dataset=dataset, column=column, row=row
                )
                .only("value_infos")
                .first()
            )
            native_value_infos = json.dumps(response)
            if existing_native_cell is not None:
                native_value_infos = merge_previous_scores_into_value_infos(
                    existing_native_cell.value_infos, native_value_infos
                )
            Cell.no_workspace_objects.update_or_create(
                dataset=dataset,
                column=column,
                row=row,
                defaults={
                    "value_infos": native_value_infos,
                    "value": value,
                    "status": status,
                    "deleted": False,
                },
            )
            # The classic engine can create reason cells while evaluating. Always
            # settle the pinned reason explicitly; never swallow its write failure.
            reason = self._create_reason_column(dataset, "", parent_column=column)
            if reason is None:
                raise RunWriteError(
                    "Native graph evaluator reason column is unavailable"
                )
            explanation = (
                response.get("reason", response.get("explanation", ""))
                if isinstance(response, dict)
                else ""
            )
            Cell.no_workspace_objects.update_or_create(
                dataset=dataset,
                column=reason,
                row=row,
                defaults={
                    "value_infos": json.dumps({"reason": explanation}),
                    "value": explanation or "",
                    "status": status,
                    "deleted": False,
                },
            )

    def _saved_choice_version(self):
        # A canonical outcome must use the version it declares, not the mutable
        # default or a global saved-choice rollout switch. Only the metric's
        # own live pin declares one; an unpinned run keeps the live choices.
        return self._resolved_version if self._native_live_pin else None

    def _runs_version(self, version):
        # Only the live pin decided at admission runs as a version; the
        # recorded default of an unpinned run only stamps it.
        return bool(self._native_live_pin) and version is self._resolved_version

    def _native_value(self, reference):
        from model_hub.services.experiment_run_writes import RunWriteError

        if reference is None or reference == "":
            return None
        if isinstance(reference, list):
            return [self._native_value(value) for value in reference]
        text = str(reference)
        if text.lower() == "output":
            return self._native_output
        if text.lower() == "prompt_chain":
            if self._native_messages is None:
                raise ValueError("native terminal prompt_chain is unavailable")
            return _format_messages_to_prompt_chain(self._native_messages)
        if text in self._native_values:
            return self._native_values[text]
        column, path = _extract_column_id_and_path(text)
        if str(column) in self._native_values:
            return _get_cell_value_with_json_path(
                SimpleNamespace(value=self._native_values[str(column)]), path
            )
        # Retain the existing tenant-scoped KB authorization, never treat an
        # arbitrary unknown UUID as a column or cross-dataset Cell reference.
        if _is_knowledge_base_uuid(reference, self.dataset):
            return text
        raise RunWriteError("evaluator mapping is outside the immutable native inputs")

    def _prepare_mapping_data(self, row, mappings):
        if not isinstance(mappings, dict):
            raise ValueError("native evaluator mapping must be an object")
        return list(mappings), [
            value if key == "call_type" else self._native_value(value)
            for key, value in mappings.items()
        ]

    def _replace_dynamic_ids(self, value, row):
        if not isinstance(value, str):
            return value

        def substitute(match):
            resolved = self._native_value(match.group(1))
            return "" if resolved is None else str(resolved)

        return re.sub(r"\{\{(.*?)\}\}", substitute, value)

    def _get_input_token_count(self, row, mappings, config=None):
        # Billing uses the same pinned values that the engine will consume.
        _, values = self._prepare_mapping_data(row, mappings)
        words = " ".join(
            value if isinstance(value, str) else json.dumps(value, default=str)
            for value in values
        )
        words += " " + str((config or {}).get("rule_prompt", ""))
        images = [
            self._native_values[key]
            for key, kind in self._native_types.items()
            if kind == "image" and key in self._native_values
        ]
        return (
            count_tiktoken_tokens(words, images)
            if count_tiktoken_tokens is not None
            else 0
        )

    def _create_reason_column(self, dataset, reason_column_name, parent_column=None):
        if self._native_preview:
            return None  # Preview diagnostics attach to logs, never result cells.
        with self._native_graph_scope():
            return super()._create_reason_column(
                dataset, reason_column_name, parent_column=parent_column
            )

    def _native_result_column(self):
        with self._native_graph_scope():
            return self._native_result_column_locked()

    def _native_result_column_locked(self):
        config = self._get_column_config(self.dataset)
        columns = list(
            Column.no_workspace_objects.filter(
                dataset=self.dataset,
                source=config["source"],
                source_id=config["source_id"],
                deleted=False,
            )[:2]
        )
        if len(columns) > 1:
            from model_hub.services.experiment_run_writes import RunWriteError

            raise RunWriteError("native evaluator result column is ambiguous")
        if not columns:
            return self._create_or_update_column(self.dataset, config, new_column=True)
        column = columns[0]
        self.experiment_dataset.columns.add(column)
        return column

    def prepare_native_rows(self, row_ids):
        """Reset only this evaluator's planned rows, never output or other cells."""
        from model_hub.services.experiment_utils import is_user_eval_stopped

        if not row_ids or is_user_eval_stopped(self.user_eval_metric_id):
            return
        from model_hub.services.experiment_run_writes import RunWriteError
        from model_hub.services.experiment_utils import is_experiment_cancelled
        from tfc.temporal.experiments.run_policy import experiment_write_lock

        self._native_row_ids = row_ids
        with (
            self._native_graph_scope(),
            experiment_write_lock(self.source_configs["experiment_id"]),
        ):
            if is_experiment_cancelled(uuid.UUID(self.source_configs["experiment_id"])):
                raise RunWriteError(
                    "native execution was cancelled before evaluator setup"
                )
            if is_user_eval_stopped(self.user_eval_metric_id):
                return
            column = self._native_result_column()
            reason = self._create_reason_column(self.dataset, "", parent_column=column)
            for target in (column, reason):
                if target is not None:
                    target.status = StatusType.RUNNING.value
                    target.save(update_fields=["status"])
                    assert self.dataset is not None
                    bulk_update_or_create_cells(
                        row_ids,
                        target.id,
                        self.dataset.id,
                        {
                            "value": "",
                            "value_infos": "{}",
                            "status": CellStatus.RUNNING.value,
                        },
                    )

    def record_upstream_failure(self, row_id, *, message):
        """Preserve the existing failed-row policy without running an eval.

        ``message`` is what the evaluator's cells say instead of a score; the
        caller chooses it from its row's kind (PROMPT_NOT_SCORED or
        AGENT_NOT_SCORED).
        """
        from model_hub.services.experiment_utils import is_user_eval_stopped
        from tfc.temporal.experiments.run_policy import (
            experiment_write_lock,
            failed_row_values,
            write_failed_row_cells,
        )

        experiment = self.experiment_dataset.experiment
        # A row (prompt or graph) keeps its outcome after a stop.
        if is_user_eval_stopped(self.user_eval_metric_id):
            return
        row = Row.no_workspace_objects.get(
            pk=row_id, dataset=self.dataset, deleted=False
        )
        column = self._native_result_column()
        reason = self._create_reason_column(self.dataset, "", parent_column=column)
        error = {
            "value": message,
            "status": CellStatus.ERROR.value,
            "value_infos": json.dumps({"reason": message}),
        }
        score = (
            failed_row_values(
                (experiment.run_policy or {}).get("error_policy"), message
            )
            or error
        )
        with self._native_graph_scope(), experiment_write_lock(experiment.id):
            if is_user_eval_stopped(self.user_eval_metric_id):
                return
            write_failed_row_cells(self.dataset, column, [row], score)
            if reason is not None:
                write_failed_row_cells(self.dataset, reason, [row], error)

    def _requires_native_prompt(self):
        """Only actual prompt references require direct terminal evidence."""

        def needs(value, mapping=False):
            if isinstance(value, dict):
                return any(
                    needs(item, mapping)
                    for key, item in value.items()
                    if not (mapping and key == "call_type")
                )
            if isinstance(value, (list, tuple)):
                return any(needs(item, mapping) for item in value)
            if not isinstance(value, str):
                return False
            return (mapping and value.lower() == "prompt_chain") or any(
                ref.lower() == "prompt_chain"
                for ref in re.findall(r"\{\{(.*?)\}\}", value)
            )

        metric = self.user_eval_metric
        config = (metric.config if metric is not None else None) or {}
        return needs(config.get("mapping", {}), True) or needs(config.get("config", {}))

    def record_execution_failure(
        self, row_id, *, response=None, value=None, unavailable_reason=None
    ):
        """Settle this planned row's result AND reason before a terminal receipt.

        Unlike the classic best-effort cell writer, persistence failures escape:
        a canonical outcome must not seal while its reason remains RUNNING.
        """
        from model_hub.services.experiment_run_writes import (
            RunWriteError,
            evaluator_reason,
        )
        from model_hub.services.experiment_utils import (
            is_experiment_cancelled,
            is_user_eval_stopped,
        )
        from tfc.temporal.experiments.run_policy import (
            experiment_write_lock,
            write_failed_row_cells,
        )

        pair = {
            "metric_id": str(self.user_eval_metric_id),
            "evaluator_version_id": self._native_version_id,
        }
        outcome = {
            **pair,
            "status": "not_assessed" if unavailable_reason else "error",
            "reason": unavailable_reason or "evaluator_execution_failed",
        }
        message = (
            "Native terminal prompt_chain is unavailable"
            if unavailable_reason
            else EVALUATION_FAILED_MESSAGE
        )
        response = response if response is not None else {"reason": message}
        if not unavailable_reason:
            # An error score keeps the reason text this
            # result cell stores (value_infos below), so the grid can show it.
            outcome["explanation"] = evaluator_reason(response) or message
        if self._native_preview:
            return self._preview_response(
                response, CellStatus.ERROR.value if value is None else value, outcome
            )
        experiment_id = uuid.UUID(self.source_configs["experiment_id"])
        # A row (prompt or graph) keeps its outcome after a stop. Its
        # evaluator cells keep what the experiment's Stop wrote: a person who
        # pressed Stop sees the Stop, not an evaluator failure.
        with self._native_graph_scope(), experiment_write_lock(experiment_id):
            if is_experiment_cancelled(experiment_id):
                return {**pair, "status": "not_assessed", "reason": "execution_stopped"}
            if is_user_eval_stopped(self.user_eval_metric_id):
                return {**pair, "status": "not_assessed", "reason": "evaluator_stopped"}
            row = Row.no_workspace_objects.get(
                pk=row_id, dataset=self.dataset, deleted=False
            )
            column = self._native_result_column()
            reason = self._create_reason_column(self.dataset, "", parent_column=column)
            # Read the Stop again: the column setup above can wait behind it.
            if is_experiment_cancelled(experiment_id):
                return {**pair, "status": "not_assessed", "reason": "execution_stopped"}
            if is_user_eval_stopped(self.user_eval_metric_id):
                return {**pair, "status": "not_assessed", "reason": "evaluator_stopped"}
            if reason is None:
                raise RunWriteError("native evaluator reason column is unavailable")
            result_error = {
                "value": CellStatus.ERROR.value if value is None else value,
                "status": CellStatus.ERROR.value,
                "value_infos": json.dumps(response),
            }
            reason_text = (
                message
                if unavailable_reason
                else (outcome.get("explanation") or message)
            )
            reason_error = {
                "value": reason_text,
                "status": CellStatus.ERROR.value,
                "value_infos": json.dumps({"reason": reason_text}),
            }
            # Preserve any inner refusal code/result while settling both cells.
            # Both writes share the experiment lock and its atomic transaction.
            # No other row, evaluator, output cell or Stop marker is reset.
            write_failed_row_cells(self.dataset, column, [row], result_error)
            write_failed_row_cells(self.dataset, reason, [row], reason_error)
            if self._native_outcome is not None:
                self._native_outcome(outcome)
        return outcome

    def evaluate_native_row(self, row_id, *, values, columns, output, messages):
        import math
        from copy import deepcopy

        from model_hub.services.experiment_run_writes import (
            RunWriteError,
            evaluator_reason,
            picked_labels,
        )
        from model_hub.services.experiment_utils import (
            is_experiment_cancelled,
            is_user_eval_stopped,
        )

        pair = {
            "metric_id": str(self.user_eval_metric_id),
            "evaluator_version_id": self._native_version_id,
        }
        if not self._native_preview and is_experiment_cancelled(
            uuid.UUID(self.source_configs["experiment_id"])
        ):
            # Stopped after this row's prompt or graph ran: send no evaluator
            # call; the row is still saved with this outcome.
            return {**pair, "status": "not_assessed", "reason": "execution_stopped"}
        if not self._native_preview and is_user_eval_stopped(self.user_eval_metric_id):
            return {**pair, "status": "not_assessed", "reason": "evaluator_stopped"}
        if messages is None and self._requires_native_prompt():
            # Modules/non-prompt terminals lack a single directly executed prompt.
            # Settle result/reason + not-assessed evidence before billing or eval.
            return self.record_execution_failure(
                row_id, unavailable_reason="prompt_chain_unavailable"
            )
        row = Row.no_workspace_objects.get(
            pk=row_id, dataset=self.dataset, deleted=False
        )
        self._native_values, self._native_types, self._native_row_context = {}, {}, {}
        for column in columns:
            value = deepcopy(values.get(column["source_id"]))
            for key in (column["source_id"], column["snapshot_id"], column["name"]):
                self._native_values[key] = value
            self._native_types[column["source_id"]] = column["data_type"]
            context_value = value
            if isinstance(value, str):
                try:
                    context_value = json.loads(value)
                except (ValueError, TypeError):
                    pass
            self._native_row_context[column["name"]] = context_value
        self._native_values[str(self.column.id)] = deepcopy(output)
        self._native_values[self.column.name] = deepcopy(output)
        self._native_row_context[self.column.name] = deepcopy(output)
        self._native_output, self._native_messages = (
            deepcopy(output),
            deepcopy(messages),
        )
        self._native_row_ids = [row_id]
        result_column = None if self._native_preview else self._native_result_column()
        # Read the Stop again just before the charge: the column setup above
        # can wait behind the Stop's cleanup. Stopped since the first read:
        # this evaluator is never called nor charged.
        if not self._native_preview and is_experiment_cancelled(
            uuid.UUID(self.source_configs["experiment_id"])
        ):
            return {**pair, "status": "not_assessed", "reason": "execution_stopped"}
        try:
            # Preserve the run_prompt preflight in addition to per-call billing.
            # No global cell/error reset is appropriate for this one pinned row.
            from sdk.utils.helpers import _get_api_call_type

            check_usage: Any = None
            try:
                from ee.usage.services.metering import check_usage as _check_usage

                check_usage = _check_usage
            except ImportError:
                pass
            if check_usage is not None:
                usage = check_usage(
                    str(self.organization_id),
                    _get_api_call_type(
                        self._charged_model() or ModelChoices.TURING_LARGE.value
                    ),
                )
                if not usage.allowed:
                    record_usage_limit_denial(self.organization_id, usage)
                    raise ValueError("Usage limit exceeded")
            metric = self.user_eval_metric
            # A preview stores no result, so it follows the setting like a
            # playground run.
            group_id = None if self._native_preview else self.user_eval_metric_id
            with engine_group("eval_column", group_id):
                response, status, value = self._process_eval_result(
                    row,
                    (metric.config if metric is not None else {}).get("mapping", {}),
                )
        except RunWriteError:
            raise  # Identity/cancellation refusals are never execution scores.
        except Exception:
            logger.exception(
                "evaluate_native_row_failed",
                row_id=str(row_id),
                metric_id=str(self.user_eval_metric_id),
            )
            return self.record_execution_failure(row_id)
        # A call already sent when the experiment is stopped was charged: its
        # result is saved, for a graph row as for a prompt row.
        if not self._native_preview and is_user_eval_stopped(self.user_eval_metric_id):
            return {**pair, "status": "not_assessed", "reason": "evaluator_stopped"}
        if status == CellStatus.ERROR.value:
            return self.record_execution_failure(row_id, response=response, value=value)
        if not self._native_preview and not self._native_graph:
            self._create_cell(self.dataset, result_column, row, response, value, status)

        def finish(outcome):
            # The score keeps why the evaluator gave it, for every kind of run.
            explanation = evaluator_reason(response)
            if explanation:
                outcome["explanation"] = explanation
            if self._native_preview:
                return self._preview_response(response, value, outcome)
            if self._native_graph:
                with self._native_graph_scope():
                    self._create_cell(
                        self.dataset, result_column, row, response, value, status
                    )
                    if self._native_outcome is not None:
                        self._native_outcome(outcome)
            return outcome

        # The parent finalizer updates classic status only after canonical seal.
        numeric = value.get("score") if isinstance(value, dict) else value
        if isinstance(numeric, bool):
            numeric = int(numeric)
        elif numeric in ("Passed", "Failed"):
            numeric = (
                int(numeric == "Passed")
                if isinstance(response.get("failure"), bool)
                else None
            )
        if isinstance(value, dict) and "choice" in value:
            from model_hub.utils.scoring import apply_choice_scores

            numeric = apply_choice_scores(
                value["choice"], self._effective_choice_scores() or {}
            )
        elif isinstance(value, dict) and "choices" in value:
            from model_hub.utils.scoring import apply_choice_scores

            scores = [
                apply_choice_scores(str(choice), self._effective_choice_scores() or {})
                for choice in value["choices"]
            ]
            valid_scores = [score for score in scores if score is not None]
            numeric = (
                sum(valid_scores) / len(valid_scores)
                if scores and len(valid_scores) == len(scores)
                else None
            )
        if (
            type(numeric) in (int, float)
            and isinstance(numeric, (int, float))
            and math.isfinite(numeric)
        ):
            return finish(
                {
                    **pair,
                    "status": "assessed",
                    "value": numeric,
                    **picked_labels(value),
                }
            )
        return finish(
            {**pair, "status": "not_assessed", "reason": "non_numeric_evaluator_output"}
        )


class CustomEvalTemplateCreateView(CreateAPIView):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    @validated_request(
        request_serializer=CustomEvalTemplateCreateSerializer,
        responses={
            200: CustomEvalTemplateCreateResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    def post(self, request):
        try:
            organization = _request_organization(request)
            if organization is None:
                return self._gm.forbidden_response("Organization context is required.")
            validated_data = request.validated_data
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

            try:
                validated_data = prepare_user_eval_config(
                    validated_data,
                    False,
                    organization=organization,
                    workspace=getattr(request, "workspace", None),
                )
            except EvalTemplate.DoesNotExist:
                return self._gm.not_found(get_error_message("MISSING_EVAL_TEMPLATE"))
            logger.debug(f"Prepared eval config: {validated_data}")
            stored_config = (
                validated_data.get("configuration")
                if validated_data.get("configuration", None)
                else validated_data.get("config")
            )
            from model_hub.services.knowledge_base_scope import KnowledgeBaseUnavailable
            from model_hub.utils.eval_knowledge_base import (
                validate_eval_config_knowledge_bases,
            )

            try:
                validate_eval_config_knowledge_bases(
                    stored_config,
                    organization=organization,
                    workspace=getattr(request, "workspace", None),
                )
            except KnowledgeBaseUnavailable as exc:
                return self._gm.bad_request(str(exc))
            # The template and its audit row land in one transaction, so a
            # template never exists without one.
            with transaction.atomic():
                eval_template = EvalTemplate.objects.create(
                    name=validated_data.get("name"),
                    organization=organization,
                    owner=OwnerChoices.USER.value,
                    eval_tags=validated_data.get("eval_tags"),
                    config=stored_config,
                    choices=validated_data.get("choices"),
                    description=validated_data.get("description"),
                    criteria=validated_data.get("criteria"),
                    multi_choice=validated_data.get("multi_choice"),
                    proxy_agi=validated_data.get("config", {}).get("proxy_agi", True),
                    visible_ui=validated_data.get("config", {}).get("visible_ui", True),
                    model=validated_data.get("config", {}).get("model", "turing_large"),
                )
                audit_eval_template_change(
                    request,
                    eval_template,
                    eval_template_audit.CREATED,
                    organization=organization,
                    route="create-custom-evals",
                )

            # Create v0 version for the new template
            try:
                from model_hub.models.evals_metric import EvalTemplateVersion
                from model_hub.utils.prompt_migration import (
                    config_to_prompt_messages,
                )

                template_config = eval_template.config or {}
                prompt_messages = validated_data.get("prompt_messages")
                if not prompt_messages:
                    prompt_messages = config_to_prompt_messages(
                        template_config,
                        eval_template.criteria,
                        template_config.get("eval_type_id"),
                    )
                EvalTemplateVersion.objects.create_version(
                    eval_template=eval_template,
                    prompt_messages=prompt_messages,
                    config_snapshot=template_config,
                    criteria=eval_template.criteria,
                    model=eval_template.model,
                    user=request.user,
                    organization=organization,
                    workspace=getattr(eval_template, "workspace", None),
                    make_default=True,
                )
            except Exception as e:
                logger.warning(f"Failed to create v0 for custom eval: {e}")

            return self._gm.success_response({"eval_template_id": eval_template.id})
        except Exception as e:
            logger.exception(f"Error in creation of custom eval template: {str(e)}")
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_CREATE_EVAL_TEMPLATE")
            )


class EvalTemplateCreateView(CreateAPIView):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    @validated_request(
        request_serializer=EvalTemplateSerializer,
        responses={
            200: ModelHubStringResultResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    def post(self, request):
        try:
            organization = _request_organization(request)
            if organization is None:
                return self._gm.forbidden_response("Organization context is required.")
            workspace = getattr(request, "workspace", None)
            validated_data = request.validated_data
            owner = validated_data.get("owner", OwnerChoices.USER.value)
            if owner != OwnerChoices.USER.value:
                return self._gm.bad_request(
                    "Only user-owned eval templates can be created through this endpoint."
                )

            from model_hub.services.knowledge_base_scope import KnowledgeBaseUnavailable
            from model_hub.utils.eval_knowledge_base import (
                validate_eval_config_knowledge_bases,
            )

            try:
                validate_eval_config_knowledge_bases(
                    validated_data.get("config"),
                    organization=organization,
                    workspace=workspace,
                )
            except KnowledgeBaseUnavailable as exc:
                return self._gm.bad_request(str(exc))

            with transaction.atomic():
                eval_template = EvalTemplate.objects.create(
                    name=validated_data.get("name"),
                    organization=organization,
                    workspace=workspace,
                    owner=owner,
                    eval_tags=validated_data.get("eval_tags"),
                    config=validated_data.get("config"),
                )
                audit_eval_template_change(
                    request,
                    eval_template,
                    eval_template_audit.CREATED,
                    organization=organization,
                    route="legacy-create",
                )
            EvalTemplateVersion.objects.create_version(
                eval_template=eval_template,
                config_snapshot=eval_template.config,
                user=request.user,
                organization=organization,
                workspace=workspace,
                eval_tags=eval_template.eval_tags,
                make_default=True,
            )

            return self._gm.success_response("success")
        except Exception as e:
            logger.exception(f"Error in creation of eval template: {str(e)}")
            return self._gm.bad_request(
                get_error_message("FAILED_TO_CREATE_EVAL_TEMPLATE")
            )


class EvalUserTemplateCreateView(CreateAPIView):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    @validated_request(
        request_serializer=EvalUserTemplateSerializer,
        responses={
            200: ModelHubStringResultResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    def post(self, request):
        try:
            organization = _request_organization(request)
            workspace = getattr(request, "workspace", None) or get_current_workspace()
            validated_data = request.validated_data

            dataset = (
                _request_dataset_queryset(request)
                .filter(id=validated_data.get("dataset_id"))
                .first()
            )
            if not dataset:
                return self._gm.not_found("Dataset not found")

            template = (
                _request_eval_template_queryset(request)
                .filter(id=validated_data.get("template_id"))
                .first()
            )
            if not template:
                return self._gm.not_found("Eval template not found")
            if template.eval_type == "remote":
                return self._gm.bad_request(
                    "Remote scorers cannot be added to a dataset."
                )

            if UserEvalMetric.objects.filter(
                _request_workspace_filter(request),
                organization=organization,
                dataset=dataset,
                name=validated_data.get("name"),
                deleted=False,
            ).exists():
                return self._gm.bad_request(get_error_message("EVAL_NAME_EXISTS"))

            mapped_column_ids = _mapped_column_ids(validated_data.get("config") or {})
            if mapped_column_ids:
                existing_column_ids = set(
                    Column.objects.filter(
                        id__in=mapped_column_ids,
                        dataset=dataset,
                        deleted=False,
                    ).values_list("id", flat=True)
                )
                if {str(column_id) for column_id in existing_column_ids} != set(
                    mapped_column_ids
                ):
                    return self._gm.bad_request(
                        "Eval mapping contains columns outside the selected dataset."
                    )

            UserEvalMetric.objects.create(
                name=validated_data.get("name"),
                organization=organization,
                workspace=workspace,
                dataset=dataset,
                template=template,
                config=validated_data.get("config"),
                user=request.user,
                model=validated_data.get("model", ModelChoices.TURING_LARGE.value),
            )

            return self._gm.success_response("success")
        except Exception as e:
            logger.exception(f"Error in creation of user eval template: {str(e)}")
            return self._gm.bad_request(
                get_error_message("FAILED_TO_CREATE_USER_EVAL_TEMP")
            )


# Define the process function for running prompts


class DatasetEvalStatsView(APIView):
    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    def _get_metrics_using_columns_batch(self, organization_id, column_ids):
        """
        Batch version of get_metrics_using_column to avoid N+1 queries.
        Fetches all UserEvalMetrics that use any of the specified column_ids.
        """

        def check_value_in_dict(d: dict, search_values: set) -> bool:
            """Check if any value from search_values exists in dictionary values."""
            for value in d.values():
                if isinstance(value, str):
                    for search_value in search_values:
                        if search_value in value or f"{{{{{search_value}}}}}" in value:
                            return True
                elif isinstance(value, dict):
                    if check_value_in_dict(value, search_values):
                        return True
            return False

        # Batch fetch all columns to get their datasets
        columns = Column.objects.filter(
            id__in=column_ids, dataset__organization_id=organization_id
        ).select_related("dataset")
        dataset_ids = {col.dataset_id for col in columns}

        # If we found datasets, filter metrics by those datasets
        if dataset_ids:
            metrics = UserEvalMetric.objects.filter(
                organization_id=organization_id,
                deleted=False,
                show_in_sidebar=True,
                dataset_id__in=dataset_ids,
            )
        else:
            metrics = UserEvalMetric.objects.filter(
                organization_id=organization_id, deleted=False, show_in_sidebar=True
            )

        # Create a set of column_ids for faster lookup
        column_id_set = {str(cid) for cid in column_ids}

        # Filter metrics in Python - check if any column_id is used
        return [
            metric
            for metric in metrics
            if (
                metric.config.get("mapping")
                and check_value_in_dict(metric.config["mapping"], column_id_set)
            )
            or (
                metric.config.get("config")
                and check_value_in_dict(metric.config["config"], column_id_set)
            )
        ]

    @validated_request(
        query_serializer=DatasetSummaryQuerySerializer,
        responses={
            200: DatasetEvalStatsResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
    )
    def get(self, request, dataset_id):
        try:
            if not is_uuid(str(dataset_id)):
                return self._gm.not_found(get_error_message("DATASET_NOT_FOUND"))

            dataset = _request_dataset_queryset(request).filter(id=dataset_id).first()
            if dataset is None:
                return self._gm.not_found(get_error_message("DATASET_NOT_FOUND"))

            # None covers every live row; a list (possibly empty) is the
            # union of the selected splits' live rows.
            row_ids = resolve_summary_row_ids(dataset, request.validated_query_data)

            # Get all evaluation columns for this dataset
            organization_id = dataset.organization_id
            column_ids = request.query_params.get("column_ids", None)
            if column_ids is not None:
                column_ids = column_ids.split(",")

            user_eval_metric_ids = []

            if column_ids is not None and len(column_ids) > 0:
                # Use batch method instead of loop to avoid N+1 queries
                metrics = self._get_metrics_using_columns_batch(
                    organization_id=organization_id, column_ids=column_ids
                )
                serializer = UserEvalMetricSerializer(metrics, many=True)
                user_eval_metric_ids = [metric.get("id") for metric in serializer.data]
                user_eval_metric_ids = list(set(user_eval_metric_ids))

                if len(user_eval_metric_ids) == 0:
                    ans = []
                    return self._gm.success_response(ans)

            if len(user_eval_metric_ids) > 0:
                template_ids = UserEvalMetric.objects.filter(
                    id__in=user_eval_metric_ids,
                    dataset_id=dataset.id,
                    organization_id=organization_id,
                    deleted=False,
                ).values_list("template_id", flat=True)
            else:
                template_ids = UserEvalMetric.objects.filter(
                    dataset_id=dataset.id,
                    organization_id=organization_id,
                    deleted=False,
                ).values_list("template_id", flat=True)

            templates = EvalTemplate.no_workspace_objects.filter(
                id__in=template_ids, deleted=False
            )

            final_data: list[Any] = []

            with ThreadPoolExecutor(max_workers=10) as executor:
                results = list(
                    executor.map(
                        lambda template: get_eval_stats(
                            template,
                            str(dataset.id),
                            user_eval_metric_ids,
                            row_ids=row_ids,
                            organization_id=organization_id,
                        ),
                        templates,
                    )
                )
                # None: an eval kind without summary figures, such as a numeric
                # one. The page refuses an answer that holds it.
                final_data.extend(stats for stats in results if stats is not None)

            if request.headers.get("X-Api-Key") is not None:
                properties = get_mixpanel_properties(
                    user=request.user, dataset_id=dataset_id
                )
                track_mixpanel_event(MixpanelEvents.SDK_DATASET_EVAL.value, properties)

            return self._gm.success_response(final_data)

        except APIException as e:
            # Scope refusals: an unknown split or version, or a saved version
            # whose historical results are not kept.
            return self._gm.custom_error_response(e.status_code, str(e.detail))
        except (ValidationError, ValueError) as e:
            return self._gm.bad_request(str(e))
        except Exception as e:
            logger.exception(f"Error in fetching evaluation stats: {str(e)}")
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_GET_OF_DATASET")
            )
