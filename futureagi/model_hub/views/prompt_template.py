import base64
import contextlib
import itertools
import json  # Add this import at the top of the file
import re
import time
import traceback
import uuid
from copy import deepcopy
from typing import Any, cast
from urllib.parse import unquote, urlparse
from uuid import UUID

import litellm
import openai
import structlog

from tfc.ee_stub import _ee_stub
from tfc.utils.ssrf_guard import safe_fetch

try:
    from ee.agenthub.prompt_generate_agent.prompt_generate import (
        PromptSuggestionGenerator,
    )
    from ee.agenthub.synthetic_data_agent.synthetic_data_agent import (
        SyntheticDataAgent,
    )
except ImportError:
    PromptSuggestionGenerator = _ee_stub("PromptSuggestionGenerator")
    SyntheticDataAgent = _ee_stub("SyntheticDataAgent")
import atexit
import concurrent.futures

from django.core.cache import cache
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import (
    DatabaseError,
    IntegrityError,
    OperationalError,
    close_old_connections,
    connection,
    models,
    transaction,
)
from django.db.models import (
    Case,
    IntegerField,
    OuterRef,
    Prefetch,
    Q,
    Subquery,
    Value,
    When,
)
from django.forms.models import model_to_dict
from django.http import Http404
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django_filters.rest_framework import DjangoFilterBackend
from rest_framework import filters, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import APIException, PermissionDenied
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.authentication import workspace_write_denied
from accounts.models import User
from accounts.models.organization import Organization
from agentic_eval.core_evals.fi_evals import *  # noqa: F403
from agentic_eval.core_evals.run_prompt.litellm_models import (
    LiteLLMModelManager,
    MissingProviderKeyError,
    UnavailableModelError,
    unavailable_model_message,
)
from agentic_eval.core_evals.run_prompt.litellm_response import RunPrompt
from analytics.utils import (
    MixpanelEvents,
    MixpanelSources,
    get_mixpanel_properties,
    track_mixpanel_event,
)
from common.utils.page_limits import API_MAX_PAGE_SIZE
from evaluations.api_call_log import record_eval_call_error
from evaluations.constants import FUTUREAGI_EVAL_TYPES
from evaluations.engine.billing import is_code_check, own_key_fee_event
from evaluations.engine.refusals import (
    INPUT_TOO_LARGE_NOT_SENT,
    input_too_large_refusal,
)
from evaluations.usage_step import single_run_event_id

# from model_hub.serializers.prompt_template import CommitSerializer, PromptExecutionFilter, PromptHistoryExecutionFilter, PromptVersionSerializer, PromptTemplateFilter, PromptTemplateSerializer, PromptExecutionSerializer, UserResponseSchemaSerializer, VersionDefaultSerializer
# from model_hub.serializers.prompt_template import CommitSerializer, PromptExecutionFilter, PromptHistoryExecutionFilter, PromptVersionSerializer, PromptTemplateFilter, PromptTemplateSerializer, PromptExecutionSerializer, UserResponseSchemaSerializer, VersionDefaultSerializer
from model_hub.models.choices import ModalityType, OwnerChoices, StatusType
from model_hub.models.develop_dataset import (
    Cell,
    Column,
    KnowledgeBaseFile,
    Row,
)
from model_hub.models.evals_metric import EvalTemplate, EvalTemplateVersion
from model_hub.models.openai_tools import openai_tool_envelope
from model_hub.models.prompt_base_template import PromptBaseTemplate
from model_hub.models.prompt_folders import PromptFolder
from model_hub.models.run_prompt import (
    PromptEvalConfig,
    PromptTemplate,
    PromptVersion,
)
from model_hub.serializers.bulk_delete_evals import (
    BulkDeletePromptEvalConfigsRequestSerializer,
    BulkDeleteUserEvalsResponseSerializer,
)
from model_hub.serializers.contracts import (
    MODEL_HUB_ERROR_RESPONSES,
    ColumnValuesRequestSerializer,
    ColumnValuesResponseSerializer,
    UploadFileResponseSerializer,
)
from model_hub.serializers.prompt_folder import PromptFolderSerializer
from model_hub.serializers.prompt_requests import (
    PromptCreateDraftRequestSerializer,
    PromptCreateDraftResponseSerializer,
    PromptRunRequestSerializer,
    PromptRunStatusQuerySerializer,
    PromptRunStatusResponseSerializer,
    PromptSetDefaultResponseSerializer,
    PromptTemplateListQuerySerializer,
    PromptTemplatePatchSerializer,
    PromptVersionsQuerySerializer,
)
from model_hub.serializers.prompt_template import (
    PROMPT_NAME_MAX_LENGTH,
    CommitSerializer,
    CompareVersionsSerializer,
    MultipleDraftSerializer,
    PromptExecutionFilter,
    PromptExecutionSerializer,
    PromptHistoryExecutionFilter,
    PromptHistoryExecutionSerializer,
    PromptTemplateFilter,
    PromptTemplateSerializer,
    SingleEvaluationConfigSerializer,
    UploadFileSerializer,
    UserResponseSchemaSerializer,
    VersionDefaultSerializer,
    _eval_binding_scope_q,
    claim_prompt_name,
    evaluation_result_key,
    normalize_prompt_variable_names,
    normalized_evaluation_results,
    prompt_name_taken,
    prompt_variable_names_answer,
    visible_prompt_evaluators,
)
from model_hub.services.prompt_placeholder import (
    PlaceholderValidationError,
    parse_placeholder_bindings,
    stored_binding_map,
    validate_placeholder_bindings,
)
from model_hub.services.prompt_service import (
    agents_using_prompt,
    delete_prompt_template,
    get_next_version_number,
    order_by_version_number,
    set_default_prompt_version,
)
from model_hub.utils.eval_template_visibility import visible_eval_template_q
from model_hub.utils.function_eval_params import (
    normalize_eval_runtime_config,
    params_with_defaults_for_response,
)
from model_hub.utils.prompt_config import (
    canonical_template_format,
    resolve_prompt_template_format,
)
from model_hub.utils.prompt_sdk_code import render_prompt_sdk_code
from model_hub.utils.remote_address import config_for_reader
from model_hub.utils.run_prompt_errors import RunPromptValidationError
from model_hub.utils.utils import (
    get_model_mode,
    remove_empty_text_from_messages,
    submit_with_retry,
    track_running_eval_count,
)
from model_hub.utils.websocket_manager import (
    get_websocket_manager,
)
from model_hub.utils.workspace_scope import (
    request_organization,
    request_workspace_filter,
    scoped_column_queryset,
    scoped_dataset_queryset,
    workspace_filter,
)
from model_hub.views.eval_runner import EvaluationRunner
from sdk.utils.helpers import (
    _emit_jev_usage,
    _get_api_call_type,
    _get_billing_event_type,
)
from tfc.constants.api_calls import APICallStatusChoices, APICallTypeChoices
from tfc.constants.levels import Level
from tfc.temporal import temporal_activity
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_errors import ApiErrorCode
from tfc.utils.base_viewset import (
    BaseModelViewSetMixin,
    BaseModelViewSetMixinWithUserOrg,
    limit_to_readable_workspace,
    reads_no_workspace_rows,
)
from tfc.utils.db_deadlock import DEADLOCK_PARTIAL_RETRY_MESSAGE, is_deadlock
from tfc.utils.error_codes import get_error_message
from tfc.utils.general_methods import GeneralMethods
from tfc.utils.pagination import (
    ExtendedPageNumberPagination,
    HeavyListPagination,
    StableCursorPagination,
)
from tfc.utils.parse_errors import parse_serialized_errors
from tfc.utils.storage import (
    MediaToolUnavailable,
    convert_image_from_url_to_base64,
    detect_audio_format,
    download_document_from_url,
    upload_audio_to_s3_duration,
    upload_document_to_s3,
    upload_image_to_s3,
    upload_key_prefix,
)
from tracer.utils.sdk_urls import sdk_api_url

logger = structlog.get_logger(__name__)

_MCP_TRUNCATION_MARKER = "\u2026 [truncated]"
# Every mark that mcp_server/response_limits.py leaves in a text it shortened.
_MCP_SHORTENED_TEXT = re.compile(
    r"\[truncated(?: \d+ chars)?\]|\[\d+ characters left out\]|\[left out: "
)


# The marks of a cut MCP answer that ordinary data does not hold.
_LEFT_OUT = re.compile(
    r"\[(?:[\d,]+ characters left out|left out: [\d,]+ bytes|truncated \d+ chars)\]"
)


def _contains_truncation_marker(value: Any, *, any_mark: bool = False) -> bool:
    """Return True if any nested string carries the MCP preview truncation marker.

    ``any_mark`` also finds the other marks of a shortened MCP answer, and the
    marker without its ellipsis, which a model may write differently.
    """
    stack: list[Any] = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, str):
            if _MCP_TRUNCATION_MARKER in item or (
                any_mark and _MCP_SHORTENED_TEXT.search(item)
            ):
                return True
        elif isinstance(item, dict):
            stack.extend(item.values())
        elif isinstance(item, (list, tuple)):
            stack.extend(item)
    return False


def _prompt_text_preview(prompt_config: Any, limit: int = 300) -> str:
    """Extract readable prompt text for compact MCP version rows.

    A text that was cut ends with the truncation marker: run_template refuses to
    save it as the prompt.
    """
    config = (
        prompt_config[0]
        if isinstance(prompt_config, list) and prompt_config
        else prompt_config
    )
    if not isinstance(config, dict):
        return ""
    chunks: list[str] = []
    for message in config.get("messages", []):
        if not isinstance(message, dict):
            continue
        content = message.get("content", "")
        if isinstance(content, str):
            chunks.append(content)
        elif isinstance(content, list):
            for part in content:
                if isinstance(part, str):
                    chunks.append(part)
                elif isinstance(part, dict) and isinstance(part.get("text"), str):
                    chunks.append(part["text"])
    text = "\n".join(chunks)
    return text if len(text) <= limit else text[:limit] + _MCP_TRUNCATION_MARKER


def _compact_prompt_version(version: PromptVersion) -> dict[str, Any]:
    config = version.prompt_config_snapshot
    if isinstance(config, list):
        config = config[0] if config else {}
    configuration = config.get("configuration", {}) if isinstance(config, dict) else {}
    labels = [
        {
            "id": str(item["promptlabel__id"]),
            "name": item["promptlabel__name"],
            "type": item["promptlabel__type"],
        }
        for item in version.labels.through.objects.filter(
            promptversion_id=version.id, promptlabel__deleted=False
        ).values("promptlabel__id", "promptlabel__name", "promptlabel__type")
    ]
    return {
        "id": str(version.id),
        "template_version": version.template_version,
        "labels": labels,
        "is_draft": bool(version.is_draft),
        "is_default": bool(version.is_default),
        "created_at": version.created_at.isoformat() if version.created_at else None,
        "commit_message": version.commit_message,
        "model": (
            configuration.get("model") if isinstance(configuration, dict) else None
        ),
        "prompt": _prompt_text_preview(version.prompt_config_snapshot),
    }


# Explicit run modes a request may name in ``is_run``.
_IS_RUN_MODES = frozenset({"prompt", "eval", "evaluation"})


def _agent_run_input_error(prompt_config: Any, variable_names: Any) -> str | None:
    """Why a prompt that an MCP client or our agent sent is refused, or None."""
    if _contains_truncation_marker(prompt_config, any_mark=True):
        return (
            "prompt_config contains text that was shortened for display "
            '("[truncated]" or "characters left out"), so saving it would lose a '
            "part of the prompt. Nothing was saved. Read the complete text with "
            "get_prompt_template and send the complete prompt_config. A prompt that "
            "needs these words can be saved in the workbench."
        )
    if not isinstance(variable_names, dict):
        return None
    if _LEFT_OUT.search(json.dumps(variable_names, default=str)):
        return (
            "variable_names contains a value that was shortened for display "
            '("characters left out"), so saving it would lose a part of the value. '
            "Nothing was saved or run. Leave variable_names out to keep the stored "
            "values, or send the complete values."
        )
    rows = {name: len(values) for name, values in variable_names.items()}
    if len(set(rows.values())) > 1:
        counts = ", ".join(f"{name}: {count}" for name, count in rows.items())
        return (
            f"variable_names has a different number of values per variable ({counts}). "
            "Send one value per row for every variable. Nothing was saved or run."
        )
    return None


def _agent_messages_error(prompt_config: Any) -> str | None:
    """Why a prompt without messages is refused, or None.

    Text in another shape is stored as it is and never reaches a model.
    """
    entry = prompt_config[0] if prompt_config else None
    messages = entry.get("messages") if isinstance(entry, dict) else None
    if (
        isinstance(messages, list)
        and messages
        and all(isinstance(message, dict) for message in messages)
    ):
        return None
    return (
        "prompt_config needs one entry with messages, for example "
        '[{"messages": [{"role": "user", "content": "Hello"}], '
        '"configuration": {"model": "gpt-4o-mini"}}]. '
        "Nothing was saved."
    )


def _requested_run(value):
    """Return the run a request asked for through ``is_run``, or False.

    Only boolean true (or the string "true") and an explicit run mode start a
    run. Any other value saves without running: false, null, empty strings,
    and "draft", which released SDKs send when they only save a draft. A run
    mode is returned normalised because downstream code compares it with
    ``== "prompt"``.
    """
    if value is True:
        return True
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized == "true":
            return True
        if normalized in _IS_RUN_MODES:
            return normalized
    return False


def _compares_without_run(request):
    """Whether this comparison only reads the saved versions.

    Only an absent, null or literal false ``is_run`` counts. Any other value,
    text included, keeps the workspace write check: a run calls a paid model.
    """
    try:
        data = request.data
    except Exception:  # noqa: BLE001 - whatever breaks, the write check stays
        # This runs during sign-in. A body that can't be read (broken, too large)
        # is for the view to refuse, not a bad token.
        return False
    if not isinstance(data, dict):
        return False
    is_run = data.get("is_run")
    return is_run is None or is_run is False


def _read_unless_run(handler):
    """Let a Viewer compare versions; the write check still refuses a run."""
    handler._workspace_write_exempt_when = _compares_without_run
    return handler


# Module-level ThreadPoolExecutor for background tasks that use instance methods
# These can't be migrated to Temporal as they require 'self' context
_PROMPT_TEMPLATE_EXECUTOR = concurrent.futures.ThreadPoolExecutor(max_workers=10)

# Register cleanup handler for graceful shutdown
atexit.register(lambda: _PROMPT_TEMPLATE_EXECUTOR.shutdown(wait=False))

_PROMPT_RUN_STATE_KEY = "_run_state"
_DEFAULT_PROMPT_RUN_STALE_SECONDS = 300


def _prompt_run_stale_timeout_seconds() -> int:
    from django.conf import settings

    try:
        value = int(
            getattr(
                settings,
                "PROMPT_RUN_STALE_TIMEOUT_SECONDS",
                _DEFAULT_PROMPT_RUN_STALE_SECONDS,
            )
        )
        return max(1, value)
    except (TypeError, ValueError):
        return _DEFAULT_PROMPT_RUN_STALE_SECONDS


def _mark_prompt_run_started(execution: PromptVersion) -> None:
    """Persist durable run-started state on the PromptVersion row."""
    now = timezone.now()
    existing = execution.metadata if isinstance(execution.metadata, dict) else {}
    execution.metadata = {
        **existing,
        _PROMPT_RUN_STATE_KEY: {
            "status": "running",
            "started_at": now.isoformat(),
            "error": None,
        },
    }
    execution.output = []
    execution.is_draft = False
    execution.updated_at = now
    execution.save(update_fields=["metadata", "output", "is_draft", "updated_at"])


def _mark_prompt_run_failed(execution: PromptVersion, message: str) -> None:
    """Persist durable terminal failure state on the PromptVersion row."""
    now = timezone.now()
    existing = execution.metadata if isinstance(execution.metadata, dict) else {}
    execution.metadata = {
        **existing,
        _PROMPT_RUN_STATE_KEY: {
            "status": "failed",
            "error": message,
            "finished_at": now.isoformat(),
        },
    }
    execution.is_draft = False
    execution.updated_at = now
    try:
        execution.save(update_fields=["metadata", "is_draft", "updated_at"])
    except (DatabaseError, ValueError, TypeError):
        logger.warning(
            "prompt_run_persist_failure_state_error",
            execution_id=str(getattr(execution, "id", "")),
        )


def _reap_stale_prompt_run_if_needed(
    execution: PromptVersion,
    *,
    still_streaming: bool,
    has_output: bool,
) -> dict | None:
    """Return durable run-state dict, reaping orphaned running entries past TTL."""
    from datetime import datetime as _dt

    from model_hub.utils.run_prompt_errors import SAFE_PROMPT_RUN_STALE_ERROR

    meta = execution.metadata
    state = (
        dict(meta[_PROMPT_RUN_STATE_KEY])
        if isinstance(meta, dict) and isinstance(meta.get(_PROMPT_RUN_STATE_KEY), dict)
        else None
    )
    if state is None:
        return None
    if state.get("status") != "running" or still_streaming or has_output:
        return state

    started_raw = state.get("started_at")
    started_at = None
    if isinstance(started_raw, str) and started_raw:
        try:
            started_at = _dt.fromisoformat(started_raw)
            if timezone.is_naive(started_at):
                started_at = timezone.make_aware(started_at)
        except ValueError:
            started_at = None
    if started_at is None:
        started_at = getattr(execution, "updated_at", None)
    if started_at is None:
        return state

    elapsed = (timezone.now() - started_at).total_seconds()
    if elapsed >= _prompt_run_stale_timeout_seconds():
        reaped_state = {
            **state,
            "status": "failed",
            "error": SAFE_PROMPT_RUN_STALE_ERROR,
            "finished_at": timezone.now().isoformat(),
            "reaped": True,
        }
        execution.metadata = {
            **(meta if isinstance(meta, dict) else {}),
            _PROMPT_RUN_STATE_KEY: reaped_state,
        }
        execution.updated_at = timezone.now()
        try:
            execution.save(update_fields=["metadata", "updated_at"])
        except (DatabaseError, ValueError, TypeError):
            logger.warning(
                "prompt_run_reap_save_failed",
                execution_id=str(getattr(execution, "id", "")),
            )
        return reaped_state
    return state


def _prompt_job_unavailable():
    # No REST bind exists yet; never dispatch unbound work, even if V1 is requested.
    # TODO: Before admitting bound jobs here, require a mandatory SQL
    # sweep or per-log Temporal registration to recover lost V1 pending stops.
    return Response(
        {"code": "prompt_job_unavailable"}, status=status.HTTP_503_SERVICE_UNAVAILABLE
    )


def _safe_background_task(func, *args, **kwargs):
    """
    Wrapper that ensures proper database connection handling in background threads.
    This replicates the safety features of the old IMPROVED_EXECUTOR.
    """

    def wrapped():
        try:
            close_old_connections()
            connection.ensure_connection()
            return func(*args, **kwargs)
        finally:
            close_old_connections()

    return wrapped


try:
    from ee.usage.utils.usage_entries import (
        count_text_tokens,
        log_and_deduct_cost_for_api_request,
    )
except ImportError:
    count_text_tokens = None
    log_and_deduct_cost_for_api_request = None

MIME_TO_EXT = {
    # Documents
    "application/pdf": "pdf",
    # Images
    "image/jpeg": "jpeg",
    "image/jpg": "jpg",
    "image/png": "png",
    "image/gif": "gif",
    "image/webp": "webp",
    # Audio
    "audio/mpeg": "mp3",
    "audio/wav": "wav",
    "audio/ogg": "ogg",
    "audio/mp4": "m4a",
    "audio/webm": "webm",
}


def is_valid_uuid(value):
    try:
        UUID(str(value))
        return True
    except ValueError:
        return False


_MEDIA_CONTENT_TYPES = frozenset({"image_url", "audio_url", "pdf_url"})


def _messages_have_media(messages: Any) -> bool:
    for message in messages or ():
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, list):
            continue
        for item in content:
            if isinstance(item, dict) and item.get("type") in _MEDIA_CONTENT_TYPES:
                return True
    return False


def _ensure_prompt_model_available(
    model_name: Any,
    organization_id: Any = None,
    workspace_id: Any = None,
) -> None:
    resolved_organization_id = _coerce_organization_id(organization_id)
    model_manager = LiteLLMModelManager(
        model_name, organization_id=resolved_organization_id
    )
    model_manager.get_provider(
        model_name=model_name,
        organization_id=resolved_organization_id,
        workspace_id=workspace_id,
    )


def _prepare_result_slots(existing: Any, size: int) -> list[Any]:
    if isinstance(existing, list):
        slots: list[Any] = list(existing)
    elif existing:
        slots = [existing]
    else:
        slots = []
    if len(slots) < size:
        slots.extend([None] * (size - len(slots)))
    return slots


def _run_was_stopped(ws_manager: Any, template_id: Any, version: str) -> bool:
    """Whether the current run was stopped by a user or replaced by a newer run."""
    return ws_manager.is_streaming_stopped(str(template_id), version) is True


def _save_stopped_row(
    execution: PromptVersion, index: int, response: Any, metadata: Any, size: int
) -> None:
    """Keep the partial text of a stopped row only where the row has no output.

    A stopped row holds the text streamed so far, often none. The saved row may
    be a finished answer, from before this run or from a newer one, and must not
    be replaced by it. The rows the run did not reach stay as they are; a slot
    for each of the ``size`` rows tells readers that the run is over.
    """
    with transaction.atomic():
        locked = PromptVersion.no_workspace_objects.select_for_update().get(
            pk=execution.pk
        )
        output = _prepare_result_slots(locked.output, size)
        if not output[index]:
            saved_metadata = _prepare_result_slots(locked.metadata, size)
            output[index] = response
            saved_metadata[index] = metadata
            locked.output = output
            locked.metadata = saved_metadata
            locked.is_draft = False
            locked.updated_at = timezone.now()
            locked.save(update_fields=["output", "is_draft", "updated_at", "metadata"])
        execution.output = locked.output
        execution.metadata = locked.metadata
        execution.is_draft = locked.is_draft


def handle_media(item: dict, model_name: str):
    """
    Handle media files in messages.
    """
    if item["type"] == "image_url":
        if not litellm.utils.supports_vision(model=model_name):
            raise RunPromptValidationError(
                f"Model {model_name} does not support image input."
            )
        if "url" in item["image_url"]:
            if item["image_url"]["url"].startswith("http://") or item["image_url"][
                "url"
            ].startswith("https://"):
                return {
                    "type": "image_url",
                    "image_url": {
                        "url": convert_image_from_url_to_base64(
                            item["image_url"]["url"]
                        )
                    },
                }
    elif item["type"] == "audio_url":
        # Allow audio placeholders for STT/TTS models regardless of litellm modal checks
        model_mode = get_model_mode(model_name)
        if model_mode not in (
            "audio",
            "stt",
            "tts",
        ) and not litellm.utils.supports_audio_input(model=model_name):
            raise ValueError(f"Model {model_name} does not support audio input.")
        try:
            url = item.get("audio_url", {}).get("url")
            if not url:
                raise ValueError("Missing audio URL")

            # SSRF-guarded: user-supplied URL; safe_fetch resolves + pins IP,
            # blocks private/link-local hosts (including 169.254.169.254),
            # and re-validates each redirect hop.
            response = safe_fetch(url, method="GET", timeout=120)
            response.raise_for_status()

            bytes_data = response.content
            encoded_string = base64.b64encode(bytes_data).decode("utf-8")
            audio_type = detect_audio_format(bytes_data)

            if not audio_type:
                raise ValueError("Could not detect audio format")

            return {
                "type": "input_audio",
                "input_audio": {"data": encoded_string, "format": audio_type},
            }

        except MediaToolUnavailable as exc:
            if model_mode == "stt":
                # Speech-to-text reads the audio_url item itself and sends the
                # audio unconverted when ffmpeg is missing (RunPrompt STT).
                logger.warning("stt_audio_not_converted", reason=str(exc))
                return item
            # Names the missing ffmpeg and the image to use; a None item would
            # fail later with an unrelated error.
            raise
        except (KeyError, ValueError) as e:
            logger.error(f"Data processing error: {e}")
        except Exception as e:
            logger.error(f"Unexpected error while processing audio: {e}")

    elif item["type"] == "pdf_url":
        if not litellm.utils.supports_pdf_input(model=model_name):
            raise ValueError(f"Model {model_name} does not support PDF input.")
        doc_url = item.get("pdf_url", {}).get("url")
        file_data, content_type = download_document_from_url(doc_url)
        file_name = item.get("pdf_url", {}).get("file_name")
        if not file_name:
            raise ValueError("File Name is required")
        encoded_file = base64.b64encode(file_data).decode("utf-8")
        base64_url = f"data:{content_type};base64,{encoded_file}"
        if doc_url and file_name:
            file_data = {
                "type": "file",
                "file": {"filename": file_name, "file_data": base64_url},
            }
            return file_data

    return None


def replace_variables(
    messages: list[dict],
    variable_names: dict,
    model_name: str,
    template_format: str = None,
) -> list[dict]:
    """
    Replace variables in message content with their corresponding values.

    Args:
        messages (List[dict]): List of message dictionaries with 'role' and 'content'
        variable_names (dict): Dictionary of variable names and their values
        model_name (str): The model name (for media handling)
        template_format (str): "jinja" to use Jinja2 engine, otherwise simple replacement.

    Returns:
        List[dict]: Messages with variables replaced in content
    """
    from model_hub.views.run_prompt import TEMPLATE_FORMAT_JINJA2, render_template

    use_jinja = canonical_template_format(template_format) == TEMPLATE_FORMAT_JINJA2

    if use_jinja:
        # Parse JSON strings into native types so Jinja2 can iterate/access them.
        # e.g. '["a","b"]' becomes a real list, '{"k":"v"}' becomes a real dict.
        import json as _json

        jinja_context = {}
        for k, v in variable_names.items():
            if isinstance(v, str):
                try:
                    parsed = _json.loads(v)
                    if isinstance(parsed, (list, dict)):
                        jinja_context[k] = parsed
                    else:
                        jinja_context[k] = v
                except (ValueError, TypeError):
                    jinja_context[k] = v
            else:
                jinja_context[k] = v
    else:
        jinja_context = None

    def _render(text):
        if use_jinja:
            return render_template(text, jinja_context, TEMPLATE_FORMAT_JINJA2)
        if not variable_names or not isinstance(text, str) or "{{" not in text:
            return text

        # Single-pass replacement so literal brace text inside a substituted value
        # is never re-expanded by later keys, and spaced or padded placeholder names
        # resolve cleanly against matching keys in variable_names.
        def _substitute(match: re.Match[str]) -> str:
            raw_key = match.group(1)
            if raw_key in variable_names:
                return str(variable_names[raw_key])
            stripped = raw_key.strip()
            if stripped in variable_names:
                return str(variable_names[stripped])
            return match.group(0)

        return re.sub(r"\{\{([^{}]+)\}\}", _substitute, text)

    processed_messages = []
    for message in messages:
        content = message["content"]
        processed_content = []

        if isinstance(content, list):
            # Process each item in the content list
            for item in content:
                if "type" not in item:
                    raise ValueError(
                        "Invalid content format. Expected a list of dictionaries with 'type' and 'text' keys."
                    )

                if item["type"] == "text":
                    text = _render(item["text"])
                    processed_content.append({"type": "text", "text": text})

                else:
                    processed_content.append(handle_media(item, model_name))

        elif isinstance(content, str):
            text = _render(content)
            processed_content.append({"type": "text", "text": text})

        processed_messages.append(
            {"role": message["role"], "content": processed_content}
        )

        logger.info(
            f"Processed content: {[content.keys() for content in processed_content]}"
        )

    return processed_messages


def replace_ids_with_column_name(prompt: str, request) -> str:
    """
    Replace column ID placeholders in the prompt with their corresponding column names.

    Args:
        prompt: A string containing placeholders in the format {{column_id}}
        request: The caller's request; only columns of its organization and
            workspace are resolved, other IDs are left as they are.

    Returns:
        The prompt string with column IDs replaced by their names
    """
    try:
        placeholders = re.findall(r"\{\{(.*?)\}\}", prompt)
        if not placeholders:
            return prompt

        # remove non uuid placeholders
        filtered_placeholders = []
        for placeholder in placeholders:
            if is_valid_uuid(placeholder):
                filtered_placeholders.append(placeholder)

        if not filtered_placeholders or len(filtered_placeholders) == 0:
            return prompt

        # Fetch all columns in a single query
        columns = {
            str(col.id): col.name
            for col in scoped_column_queryset(request).filter(
                id__in=filtered_placeholders
            )
        }
        for placeholder in filtered_placeholders:
            try:
                if placeholder in columns:
                    prompt = prompt.replace(
                        f"{{{{{placeholder}}}}}", f"{{{{{columns[placeholder]}}}}}"
                    )
            except Exception as e:
                logger.error(f"Error replacing column ID {placeholder}: {str(e)}")
        return prompt
    except Exception as e:
        logger.exception(f"Error replacing IDs with column names: {str(e)}")
        return prompt


async def replace_ids_with_column_name_async(
    prompt: str, workspace, organization_id
) -> str:
    """
    Async version of replace_ids_with_column_name for use in async contexts (e.g., WebSocket consumers).

    Replace column ID placeholders in the prompt with their corresponding column names.

    Args:
        prompt: A string containing placeholders in the format {{column_id}}
        workspace: The caller's workspace.
        organization_id: The caller's organization; only its columns, in the
            workspace, are resolved, other IDs are left as they are.

    Returns:
        The prompt string with column IDs replaced by their names
    """
    from asgiref.sync import sync_to_async

    try:
        placeholders = re.findall(r"\{\{(.*?)\}\}", prompt)
        if not placeholders:
            return prompt

        # remove non uuid placeholders
        filtered_placeholders = []
        for placeholder in placeholders:
            if is_valid_uuid(placeholder):
                filtered_placeholders.append(placeholder)

        if not filtered_placeholders or len(filtered_placeholders) == 0:
            return prompt

        # Fetch all columns in a single query (wrapped with sync_to_async)
        @sync_to_async
        def fetch_columns():
            return {
                str(col.id): col.name
                for col in Column.no_workspace_objects.filter(
                    workspace_filter(workspace, field_name="dataset__workspace"),
                    id__in=filtered_placeholders,
                    dataset__organization_id=organization_id,
                    dataset__deleted=False,
                )
            }

        columns = await fetch_columns()

        for placeholder in filtered_placeholders:
            try:
                if placeholder in columns:
                    prompt = prompt.replace(
                        f"{{{{{placeholder}}}}}", f"{{{{{columns[placeholder]}}}}}"
                    )
            except Exception as e:
                logger.error(f"Error replacing column ID {placeholder}: {str(e)}")
        return prompt
    except Exception as e:
        logger.exception(f"Error replacing IDs with column names (async): {str(e)}")
        return prompt


def _coerce_organization_id(organization_or_id):
    return getattr(organization_or_id, "id", organization_or_id)


def _request_organization_id(request):
    return _coerce_organization_id(request_organization(request))


def _create_next_prompt_draft(template, organization_id, *, is_draft=True, **fields):
    def create():
        number = get_next_version_number(template.pk, organization_id)
        return PromptVersion.objects.create(
            original_template=template,
            template_version=f"v{number}",
            is_draft=is_draft,
            output=None,
            **fields,
        )

    try:
        # A competing insert must not break the enclosing template transaction.
        with transaction.atomic():
            return create()
    except IntegrityError as exc:
        if "unique" not in str(exc).lower() and "duplicate" not in str(exc).lower():
            raise
    return create()


def _find_reusable_committed_fork(
    source: PromptVersion,
    snapshot: dict,
    *,
    run_index: int | None,
    inputs: dict,
) -> PromptVersion | None:
    """Find a matching version with no labels, commit message or saved scores."""
    candidates = PromptVersion.objects.select_for_update(
        of=("self",), no_key=True
    ).filter(
        original_template_id=source.original_template_id,
        prompt_config_snapshot=snapshot,
        deleted=False,
        is_default=False,
        is_draft=False,
        # A manual commit writes a string even when its message is blank.
        commit_message__isnull=True,
        evaluation_results={},
        labels__isnull=True,
        label_heads__isnull=True,
    )
    # An indexed run keeps the other rows of the previous output.
    if run_index is not None:
        candidates = candidates.filter(**inputs)
    return candidates.exclude(pk=source.pk).order_by("-created_at").first()


class UserResponseSchemaViewSet(
    BaseModelViewSetMixinWithUserOrg, viewsets.ModelViewSet
):
    serializer_class = UserResponseSchemaSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        # Get base queryset with automatic filtering from mixin
        return super().get_queryset()

    def perform_create(self, serializer):
        organization = request_organization(self.request)
        if organization is None:
            raise PermissionDenied("Organization context is required.")
        serializer.save(organization=organization)

    def perform_update(self, serializer):
        organization = request_organization(self.request)
        if organization is None:
            raise PermissionDenied("Organization context is required.")
        serializer.save(organization=organization)


class UploadFileView(APIView):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    def _request_organization_id(self, request):
        organization = request_organization(request)
        return str(organization.id) if organization else None

    def _file_name_from_link(self, link):
        path = urlparse(link).path
        file_name = unquote(path.rsplit("/", 1)[-1])
        return file_name or None

    def _file_name_with_extension(self, file_name, url):
        if not file_name or "." in file_name:
            return file_name

        try:
            response = safe_fetch(url, method="HEAD", timeout=10)
            content_type = (
                response.headers.get("Content-Type", "").split(";")[0].strip()
            )

            if content_type in MIME_TO_EXT:
                return f"{file_name}.{MIME_TO_EXT[content_type]}"

        except ValueError as e:
            # SSRF rejection / bad URL / bad response — log and fall through
            # to path-extension inspection so a bad HEAD doesn't drop the file.
            logger.info(f"safe_fetch failed for file name extension check: {e}")

        path_extension = urlparse(url).path.rsplit(".", 1)[-1]
        if path_extension and "/" not in path_extension and len(path_extension) <= 8:
            return f"{file_name}.{path_extension}"
        return file_name

    def _convert_to_base64(self, file):
        """Convert file content to base64 string with mime type prefix"""
        try:
            audio_content = file.read()
            if not audio_content:
                raise ValueError("Empty file content")

            base64_audio = base64.b64encode(audio_content).decode("utf-8")

            mime_type = file.content_type
            if not mime_type:
                raise ValueError("Missing content type")

            base64_string_with_mime = f"data:{mime_type};base64,{base64_audio}"
            return base64_string_with_mime

        except (AttributeError, UnicodeDecodeError) as e:
            logger.error(f"Error encoding file to base64: {str(e)}")
            raise ValueError(f"Failed to encode file: {str(e)}")  # noqa: B904
        except Exception as e:
            logger.exception(f"Unexpected error in base64 conversion: {str(e)}")
            raise ValueError(f"Failed to process file: {str(e)}")  # noqa: B904

    @validated_request(
        request_serializer=UploadFileSerializer,
        responses={200: UploadFileResponseSerializer, **MODEL_HUB_ERROR_RESPONSES},
        reject_unknown_fields=True,
    )
    def post(self, request):
        try:
            validated_data = request.validated_data

            files = validated_data.get("files")
            links = validated_data.get("links")
            media_type = validated_data["type"]
            urls = []
            org_id = self._request_organization_id(request)
            # Keys name the uploading organization (tempcust/<org_id>/...), so a
            # script scenario can load only its own organization's upload.
            key_prefix = upload_key_prefix(org_id)
            if media_type in ["image", "audio", "pdf", "text"]:
                upload_func = (
                    upload_image_to_s3
                    if media_type == "image"
                    else (
                        upload_audio_to_s3_duration
                        if media_type == "audio"
                        else upload_document_to_s3
                    )
                )
                if files or links:
                    source_items = files or links
                    for item in source_items:
                        try:
                            if files:
                                file_name = getattr(item, "name", None)
                                item = self._convert_to_base64(item)
                            else:
                                file_name = self._file_name_from_link(item)

                            if upload_func == upload_audio_to_s3_duration:
                                url, _ = upload_func(
                                    item,
                                    bucket_name="fi-customer-data-dev",
                                    org_id=org_id,
                                    key_prefix=key_prefix,
                                )
                            else:
                                url = upload_func(
                                    item,
                                    bucket_name="fi-customer-data-dev",
                                    org_id=org_id,
                                    key_prefix=key_prefix,
                                )
                            file_name = self._file_name_with_extension(file_name, url)
                            urls.append({"url": url, "file_name": file_name})
                        except Exception as e:
                            urls.append(
                                {"url": None, "error": str(e), "file_name": None}
                            )
                    return self._gm.success_response(urls)
        except Exception as e:
            logger.error(f"Error uploading file: {str(e)}")
            return self._gm.bad_request("Failed to upload file.")


def _clear_binding_results(binding: PromptEvalConfig) -> None:
    """Discard only this binding's previous evaluator output while editing it."""
    versions = (
        PromptVersion.no_workspace_objects.select_for_update()
        .filter(original_template_id=binding.prompt_template_id)
        .only("id", "evaluation_results")
        .order_by("id")
    )
    binding_key = str(binding.id)
    for version in versions.iterator(chunk_size=100):
        results = version.evaluation_results
        if not isinstance(results, dict):
            continue
        keep = {
            key: value
            for key, value in results.items()
            if evaluation_result_key(key) != binding_key
        }
        if len(keep) != len(results):
            PromptVersion.no_workspace_objects.filter(pk=version.pk).update(
                evaluation_results=keep
            )


def _is_expected_row_failure(exc):
    """Whether a failed prompt row is an expected user/provider failure.

    RunPrompt re-raises provider errors as a plain ``Exception`` carrying a
    concise message, so the original error is looked up on the cause/context
    chain. Expected failures are a missing provider key and any provider API
    error (litellm's errors all derive from ``openai.APIError``: auth, rate
    limit, bad request, timeout, ...). Anything else is a bug.
    """
    seen = set()
    while exc is not None and id(exc) not in seen:
        if isinstance(exc, (MissingProviderKeyError, openai.APIError)):
            return True
        seen.add(id(exc))
        exc = exc.__cause__ or exc.__context__
    return False


def _prompt_has_answer(execution, index):
    def at(values):
        if isinstance(values, list):
            return values[index] if index < len(values) else None
        return values if index == 0 else None

    # Older runs saved the error of a failed row as its output, without metadata.
    metadata = at(execution.metadata)
    return (
        bool(metadata)
        and not (isinstance(metadata, dict) and metadata.get("error"))
        and at(execution.output) is not None
    )


class PromptTemplateViewSet(BaseModelViewSetMixin, viewsets.ModelViewSet):
    queryset = PromptTemplate.no_workspace_objects.all()
    serializer_class = PromptTemplateSerializer
    permission_classes = [IsAuthenticated]
    pagination_class = ExtendedPageNumberPagination
    filter_backends = [
        DjangoFilterBackend,
        filters.SearchFilter,
        filters.OrderingFilter,
    ]
    filterset_class = PromptTemplateFilter
    search_fields = ["name"]
    ordering_fields = ["name", "created_at"]
    _gm = GeneralMethods()

    def get_queryset(self):
        # BaseModelManager automatically handles workspace, organization, and soft delete filtering
        queryset = super().get_queryset()

        # Filter templates by modality (configuration.model_detail.type in prompt_config_snapshot)
        modality = self.request.query_params.getlist("modality")
        if modality and ModalityType.ALL not in modality:
            version_filter = Q(
                prompt_config_snapshot__configuration__model_detail__type__in=modality,
            )
            # Records without a type field default to 'chat'
            if ModalityType.CHAT in modality:
                version_filter |= Q(
                    prompt_config_snapshot__configuration__model_detail__type__isnull=True,
                )
            template_ids = (
                PromptVersion.objects.filter(deleted=False)
                .filter(version_filter)
                .values_list("original_template_id", flat=True)
            )
            queryset = queryset.filter(id__in=template_ids)

        return queryset

    def get_serializer_class(self):
        if self.action == "partial_update":
            return PromptTemplatePatchSerializer
        return self.serializer_class

    def perform_create(self, serializer):
        organization = request_organization(self.request)
        if organization is None:
            raise PermissionDenied("Organization context is required.")
        serializer.save(
            organization=organization,
            workspace=getattr(self.request, "workspace", None),
            created_by=self.request.user,
        )

    # The serializer locks the name while it checks it. The lock must last until
    # the prompt is written, so both happen in one transaction. PATCH uses update.
    @transaction.atomic
    def create(self, request, *args, **kwargs):
        return super().create(request, *args, **kwargs)

    @transaction.atomic
    def update(self, request, *args, **kwargs):
        return super().update(request, *args, **kwargs)

    def _duplicate_name_response(self):
        return self._gm.custom_error_response(
            status.HTTP_400_BAD_REQUEST,
            get_error_message("TEMPLATE_ALREADY_EXIST"),
            code="TEMPLATE_ALREADY_EXIST",
        )

    @property
    def paginator(self):
        if not hasattr(self, "_paginator"):
            self._paginator: StableCursorPagination | ExtendedPageNumberPagination = (
                StableCursorPagination()
                if (
                    getattr(self, "action", None) == "list"
                    and self.request is not None
                    and "cursor" in self.request.query_params
                )
                else self.pagination_class()
            )
        return self._paginator

    @validated_request(query_serializer=PromptTemplateListQuerySerializer)
    def list(self, request, *args, **kwargs):
        return super().list(request, *args, **kwargs)

    def retrieve(self, request, *args, **kwargs):
        """
        Retrieve a prompt template with version history and execution data.
        Handles caching and error cases.
        """
        try:
            # Get version and instance
            request.query_params.get("version")
            instance = get_object_or_404(self.get_queryset(), pk=kwargs["pk"])

            # Serialize base instance data
            serializer = self.get_serializer(instance)
            response = Response(serializer.data)

            # Prioritize draft versions — they contain the latest unsaved edits
            # (e.g. template_format changes) that haven't been committed yet.
            org = request_organization(self.request)
            if org is None:
                return self._gm.forbidden_response("Organization context is required.")
            base_qs = PromptVersion.objects.filter(
                original_template=instance,
                original_template__organization=org,
                deleted=False,
            )
            draft_execution = (
                base_qs.filter(is_draft=True).order_by("-created_at").first()
            )
            if draft_execution:
                execution = draft_execution
            elif base_qs.filter(is_default=True).exists():
                execution = (
                    base_qs.filter(is_default=True)
                    .order_by("-is_default", "-created_at")
                    .first()
                )
            elif base_qs.filter(is_draft=False).exists():
                execution = (
                    base_qs.filter(is_draft=False)
                    .order_by("-is_default", "-created_at")
                    .first()
                )
            elif base_qs.exists():
                execution = base_qs.order_by("-is_default", "-created_at").first()
            else:
                # Opening a versionless template creates its first draft, so
                # only roles that may write to the workspace can do that.
                draft_workspace = (
                    getattr(request, "workspace", None) or instance.workspace
                )
                if draft_workspace is not None:
                    can_draft = request.user.can_write_to_workspace(draft_workspace)
                elif org is not None and instance.organization_id == org.id:
                    # A legacy template with no workspace follows the
                    # no-workspace write rule: organization Admin or Owner.
                    org_level = request.user.get_membership_level(org)
                    can_draft = org_level is not None and org_level >= Level.ADMIN
                else:
                    can_draft = False
                if not can_draft:
                    denied = workspace_write_denied(request)
                    raise PermissionDenied(
                        detail=str(denied.detail),
                        code="no_saved_version",
                    )
                dummy_data = {
                    "name": "",
                    "prompt_config": [
                        {
                            "messages": [
                                {
                                    "role": "system",
                                    "content": [{"type": "text", "text": ""}],
                                },
                                {
                                    "role": "user",
                                    "content": [{"type": "text", "text": ""}],
                                },
                            ]
                        }
                    ],
                }
                execution = PromptVersion.objects.create(
                    original_template=instance,
                    template_version="v1",
                    prompt_config_snapshot=dummy_data.get("prompt_config")[0],
                    variable_names=prompt_variable_names_answer(
                        instance.variable_names
                    ),
                    evaluation_configs={},
                    output=None,
                    is_draft=True,
                )
                # Lets in-process callers such as MCP tell this insert from a read.
                cast(Any, response).created_first_draft = True

            # Add metadata
            response.data.update({"last_saved": instance.updated_at})

            # Get output and variables
            response.data["prompt_config"] = (
                [execution.prompt_config_snapshot]
                if isinstance(execution.prompt_config_snapshot, dict)
                else execution.prompt_config_snapshot
            )
            response.data["version"] = execution.template_version
            response.data["variable_names"] = prompt_variable_names_answer(
                execution.variable_names
            )
            response.data["output"] = execution.output
            response.data["is_draft"] = execution.is_draft
            response.data["metadata"] = execution.metadata

            variable_names = normalize_prompt_variable_names(execution.variable_names)

            # Calculate max length for iterations
            max_len = max(
                (len(values) for values in variable_names.values()), default=1
            )

            # Get error message
            error_message = getattr(execution, "error_message", None)

            # Handle missing output - check cache
            if not response.data["output"]:
                response.data["output"] = []
                version = execution.template_version

                for i in range(max_len):
                    cache_key = (
                        f"prompt_template_{instance.id}_{version}_run_prompt_{i}"
                    )
                    cached_data = cache.get(cache_key)

                    if cached_data:
                        response.data["output"].append(cached_data.get("response"))
                        response.data["last_chunk_pos"] = cached_data.get(
                            "last_chunk_pos"
                        )
                        error_message = cached_data.get("error") or error_message

            response.data["error_message"] = error_message
            if getattr(request, "mcp_response", False):
                # Long outputs would push the answer over the size limit, and the
                # prompt text would be shortened. get_prompt_run returns them.
                for field in ("output", "metadata", "last_chunk_pos"):
                    response.data.pop(field, None)
                default_execution = (
                    base_qs.filter(is_default=True).order_by("-created_at").first()
                )
                response.data.update(
                    {
                        "shown_version": execution.template_version,
                        "shown_version_is_draft": bool(execution.is_draft),
                        "default_version": (
                            default_execution.template_version
                            if default_execution
                            else None
                        ),
                    }
                )
            # The delete dialog names them: deleting the prompt changes them.
            response.data["used_by_agents"] = agents_using_prompt(
                instance, getattr(request, "workspace", None)
            )
            return response

        except (PermissionDenied, Http404):
            raise
        except Exception as e:
            logger.exception(f"Error retrieving prompt template: {str(e)}")
            return self._gm.bad_request(f"Failed to retrieve template: {str(e)}")

    @action(detail=False, methods=["get"], url_path="get-template-by-name")
    def get_template_by_name(self, request):
        """
        Retrieve a prompt template by name.
        If no version is specified, returns the default version (is_default=True).
        If a version is specified, returns that specific version.
        """
        try:
            name = request.query_params.get("name")
            version = request.query_params.get("version")

            if not name:
                return self._gm.bad_request("Template name is required")

            org = request_organization(request)
            if org is None:
                return self._gm.forbidden_response("Organization context is required.")
            try:
                template = get_object_or_404(self.get_queryset(), name__exact=name)
            except PromptTemplate.MultipleObjectsReturned:
                return self._gm.custom_error_response(
                    status.HTTP_400_BAD_REQUEST,
                    "Multiple prompt templates match this name.",
                    code=ApiErrorCode.AMBIGUOUS_NAME.value,
                )

            # Base queryset: all prompt versions for this template
            base_qs = PromptVersion.objects.filter(
                original_template=template,
                original_template__organization=org,
                deleted=False,
            )

            execution = None

            # If a specific version is requested, fetch that directly.
            if version:
                try:
                    execution = base_qs.get(template_version=version)
                except PromptVersion.DoesNotExist:
                    return self._gm.bad_request(
                        f"No version '{version}' found for this template"
                    )
            else:
                # If no version specified, try to get the default version
                try:
                    execution = base_qs.get(is_default=True)
                except PromptVersion.DoesNotExist:
                    # If no default version exists, use fallback logic:
                    # 1. Get the latest non-draft version
                    # 2. If no non-draft versions, get the latest version overall
                    try:
                        # First try to get the latest non-draft version
                        execution = (
                            base_qs.filter(is_draft=False)
                            .order_by("-created_at")
                            .first()
                        )
                        if not execution:
                            # If no non-draft versions exist, get the latest version overall
                            execution = base_qs.order_by("-created_at").first()

                        if not execution:
                            return self._gm.bad_request(
                                "No versions found for this template."
                            )

                    except Exception as e:
                        logger.exception(f"Error getting fallback version: {str(e)}")
                        return self._gm.bad_request(
                            "Error retrieving template version. Please specify a version explicitly."
                        )

            if not execution:
                return self._gm.bad_request("No valid version found for this template")

            serializer = PromptTemplateSerializer(template)
            response_data = serializer.data

            response_data["metadata"] = execution.metadata
            # Add execution-specific data
            response_data.update(
                {
                    "prompt_config": (
                        [execution.prompt_config_snapshot]
                        if isinstance(execution.prompt_config_snapshot, dict)
                        else execution.prompt_config_snapshot
                    ),
                    "version": execution.template_version,
                    "variable_names": prompt_variable_names_answer(
                        execution.variable_names
                    ),
                    "output": execution.output,
                    "is_draft": execution.is_draft,
                    "is_default": execution.is_default,
                    "is_fallback_version": not execution.is_default
                    and not version,  # Indicates if this is a fallback version
                }
            )

            return Response(response_data)

        except (Http404, APIException):
            raise
        except Exception as e:
            logger.exception(f"Error retrieving prompt template: {str(e)}")
            return self._gm.bad_request(f"Failed to retrieve template: {str(e)}")

    @action(detail=True, methods=["get"], url_path="stop-streaming")
    def stop_streaming(self, request, *args, **kwargs):
        versions = request.GET.getlist("version", [])
        template = get_object_or_404(self.get_queryset(), pk=kwargs["pk"])
        session_uuids = request.GET.getlist("session_uuid", [])

        try:
            versions = list(set(versions))
            if len(versions) > 3:
                return self._gm.bad_request(get_error_message("MAX_3_VERSIONS_ALLOWED"))
            if not all(re.match(r"^v\d+$", version) for version in versions):
                raise ValueError("Invalid version format")

            # Use centralized WebSocket manager
            ws_manager = get_websocket_manager(_request_organization_id(request))
            result = ws_manager.handle_stop_streaming_request(
                str(template.id), versions, session_uuids
            )

            if result["status"] == "success":
                return self._gm.success_response(result["message"])
            else:
                return self._gm.bad_request(result["message"])

        except Exception as e:
            logger.exception(f"Error in stop_streaming: {str(e)}")
            return self._gm.bad_request(get_error_message("INVALID_VERSION_PROVIDED"))

    @action(detail=True, methods=["get"], url_path="all-variables")
    def get_all_variables(self, request, pk=None):
        """Get all variables from template and its executions"""
        try:
            parent_template = self.get_object()

            # # Fetch all related executions efficiently using values()
            # executions = PromptVersion.objects.filter(
            #     original_template=parent_template,
            #     original_template__organization=getattr(request, "organization", None) or request.user.organization,
            #     deleted=False
            # ).values_list('variable_names', flat=True)

            # # Aggregate variables using dictionary comprehension
            # all_variables = {}
            # for vars_dict in executions:
            #     if vars_dict:
            #         all_variables.update(vars_dict)

            return self._gm.success_response(
                {
                    "variable_names": prompt_variable_names_answer(
                        parent_template.variable_names
                    )
                }
            )

        except Exception as e:
            logger.exception(f"Error getting variables: {str(e)}")
            return self._gm.bad_request(get_error_message("UNABLE_TO_GET_VARIABLES"))

    @action(detail=True, methods=["get"], url_path="get-next-version")
    def get_next_version(self, request, pk=None):
        """Get the next version of the PromptTemplate"""
        try:
            org = request_organization(request)
            if org is None:
                return self._gm.forbidden_response("Organization context is required.")
            parent_template = self.get_object()
            next_version = get_next_version_number(parent_template.id, org.id)
            return self._gm.success_response({"next_version": f"v{next_version}"})
        except Exception as e:
            logger.exception(f"Error getting next version: {str(e)}")
            return self._gm.bad_request(get_error_message("UNABLE_TO_GET_NEXT_VERSION"))

    @_read_unless_run
    @action(detail=True, methods=["post"], url_path="compare-versions")
    def compare_versions(self, request, pk=None):
        """
        Compare different versions of the PromptTemplate.
        """
        try:
            parent_template = self.get_object()
            serializer = CompareVersionsSerializer(data=request.data)
            if not serializer.is_valid():
                return self._gm.bad_request(str(parse_serialized_errors(serializer)))

            versions = serializer.validated_data.get("versions", [])
            is_run = _requested_run(serializer.validated_data.get("is_run", False))

            if len(versions) < 2:
                return self._gm.bad_request(
                    "At least two versions are required for comparison."
                )

            org = request_organization(self.request)
            if org is None:
                return self._gm.forbidden_response("Organization context is required.")
            # Get all execution objects in one query
            execution_objs = list(
                PromptVersion.objects.filter(
                    original_template__organization=org,
                    template_version__in=versions,
                    deleted=False,
                    original_template__id=parent_template.id,
                )
            )
            execution_map = {obj.template_version: obj for obj in execution_objs}
            if len(execution_map) != len(versions):
                return self._gm.bad_request(get_error_message("VERSION_NOT_EXIST"))

            # Process each version
            response = []
            for version in versions:
                obj = execution_map[version]

                # Run if requested
                if is_run:
                    template = obj.original_template
                    # _, created = PromptVersion.objects.get_or_create(
                    #     original_template=template.root_template or template,
                    #     template_version=version if version else template.version,
                    #     defaults={
                    #         'prompt_config_snapshot': template.prompt_config[0],
                    #         'template_name': template.name,
                    #         'variable_names': template.variable_names,
                    #         'evaluation_configs': template.evaluation_configs,
                    #         'output': None,
                    #         'is_draft': False
                    #     }
                    # )
                    # if created:
                    #     template.is_draft = False
                    #     template.save(update_fields=['is_draft'])
                    _PROMPT_TEMPLATE_EXECUTOR.submit(
                        _safe_background_task(
                            self.run,  # Your existing sync function
                            template,
                            obj,
                            _request_organization_id(self.request),
                            version,
                            is_run,
                            workspace=request.workspace,
                        )
                    )

                # Serialize response
                response.append(PromptHistoryExecutionSerializer(obj).data)

            return self._gm.success_response(
                {"data": response, "next_version": f"v{len(execution_objs) + 1}"}
            )

        except Exception as e:
            logger.exception(f"Error in comparing versions: {str(e)}")
            return self._gm.bad_request(
                f"Failed to compare versions: {get_error_message('VERSION_COMPARISON_FAILED')}"
            )

    @action(detail=True, methods=["post"], url_path="add-new-draft")
    def add_new_draft(self, request, pk=None):
        """
        Create a new draft version of the PromptTemplate and return its details.
        """
        try:
            org = request_organization(request)
            if org is None:
                return self._gm.forbidden_response("Organization context is required.")
            parent_template = self.get_object()
            validated_data = MultipleDraftSerializer(request.data).data

            # Use atomic version generation for the first draft
            base_version = get_next_version_number(
                parent_template.id,
                org.id,
            )
            logger.info(f"Base version: {base_version}")

            prompt_versions = []
            for i, prompt in enumerate(validated_data.get("new_prompts", [])):
                prompt_updates = prompt.get("prompt_config", [])
                variable_names = prompt_variable_names_answer(
                    prompt.get("variable_names", {})
                )
                evaluation_configs = prompt.get("evaluation_configs") or []
                metadata = prompt.get("metadata", {})

                prompt_versions.append(
                    PromptVersion(
                        template_version=f"v{base_version + i}",
                        original_template=parent_template,
                        prompt_config_snapshot=(
                            prompt_updates[0] if prompt_updates else {}
                        ),
                        variable_names=variable_names,
                        evaluation_configs=evaluation_configs,
                        is_default=False,
                        is_draft=True,
                        output=None,
                        metadata=metadata,
                    )
                )

            PromptVersion.objects.bulk_create(prompt_versions)

            if request.headers.get("X-Api-Key") is not None:
                properties = get_mixpanel_properties(
                    user=request.user, prompt_template=parent_template
                )
                track_mixpanel_event(
                    MixpanelEvents.SDK_PROMPT_CREATE_DRAFT.value, properties
                )

            # Return the draft details
            return self._gm.success_response(
                PromptHistoryExecutionSerializer(prompt_versions, many=True).data
            )

        except Exception as e:
            # Handle potential duplicate version error for bulk_create
            if "unique" in str(e).lower() or "duplicate" in str(e).lower():
                try:
                    time.sleep(0.5)
                    # Retry with fresh version numbers
                    base_version = get_next_version_number(
                        parent_template.id,
                        org.id,
                    )

                    # Recreate prompt_versions with new version numbers
                    prompt_versions = []
                    for i, prompt in enumerate(validated_data.get("new_prompts", [])):
                        prompt_updates = prompt.get("prompt_config", [])
                        variable_names = prompt_variable_names_answer(
                            prompt.get("variable_names", {})
                        )
                        evaluation_configs = prompt.get("evaluation_configs") or []
                        metadata = prompt.get("metadata", {})
                        prompt_versions.append(
                            PromptVersion(
                                template_version=f"v{base_version + i}",
                                original_template=parent_template,
                                prompt_config_snapshot=(
                                    prompt_updates[0] if prompt_updates else {}
                                ),
                                variable_names=variable_names,
                                evaluation_configs=evaluation_configs,
                                is_default=False,
                                is_draft=True,
                                output=None,
                                metadata=metadata,
                            )
                        )

                    PromptVersion.objects.bulk_create(prompt_versions)
                    return self._gm.success_response(
                        PromptHistoryExecutionSerializer(
                            prompt_versions, many=True
                        ).data
                    )

                except Exception as retry_e:
                    logger.exception(f"Error in retry bulk_create: {str(retry_e)}")
                    return self._gm.bad_request(
                        f"Failed to create draft after retry: {get_error_message('DRAFT_CREATION_FAILED')}"
                    )

            logger.exception(f"Error in creation of draft: {str(e)}")
            return self._gm.bad_request(
                f"Failed to create draft: {get_error_message('DRAFT_CREATION_FAILED')}"
            )

    @validated_request(
        request_serializer=PromptCreateDraftRequestSerializer,
        responses={
            200: PromptCreateDraftResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
    )
    @action(detail=False, methods=["post"], url_path="create-draft")
    def create_draft(self, request):
        """
        Create a draft version of the PromptTemplate and return its details.
        """
        try:
            validated_data = request.validated_data
            prompt_config = validated_data["prompt_config"]
            prompt_name = validated_data.get("name") or ""
            is_draft = validated_data.get("is_draft", True)
            variable_names = validated_data.get("variable_names") or {}
            if getattr(request, "mcp_response", False):
                input_error = _agent_run_input_error(prompt_config, variable_names)
                if input_error:
                    return self._gm.bad_request(input_error)
                shape_error = _agent_messages_error(prompt_config)
                if shape_error:
                    return self._gm.bad_request(shape_error)
            description = validated_data.get("description") or ""
            metadata = validated_data.get("metadata") or {}
            org = request_organization(request)
            if org is None:
                return self._gm.forbidden_response("Organization context is required.")
            prompt_base_template = validated_data.get("prompt_base_template")
            prompt_folder = validated_data.get("prompt_folder")

            if prompt_base_template:
                try:
                    prompt_base_template = PromptBaseTemplate.no_workspace_objects.get(
                        (
                            models.Q(organization_id=org.id)
                            & request_workspace_filter(request)
                        )
                        | models.Q(
                            is_sample=True,
                            organization__isnull=True,
                            workspace__isnull=True,
                        ),
                        id=prompt_base_template,
                        deleted=False,
                    )
                except Exception as e:
                    return self._gm.bad_request(
                        f"Prompt base template not found: {str(e)}"
                    )

            if prompt_folder:
                try:
                    prompt_folder = PromptFolder.no_workspace_objects.filter(
                        request_workspace_filter(request),
                        id=prompt_folder,
                        organization=org,
                        deleted=False,
                    ).first()
                except Exception as e:
                    return self._gm.bad_request(f"Prompt folder not found: {str(e)}")
                if prompt_folder is None:
                    return self._gm.bad_request("Prompt folder not found")

            # A name is locked from its check until the draft is written.
            with transaction.atomic():
                if not prompt_name:
                    # Find the next available number for Untitled-N
                    existing_untitled = PromptTemplate.objects.filter(
                        name__startswith="Untitled-",
                        organization=org,
                    ).values_list("name", flat=True)

                    # Extract numbers from existing Untitled-N names
                    used_numbers = set()
                    for name in existing_untitled:
                        try:
                            num = int(name.split("-")[1])
                            used_numbers.add(num)
                        except (IndexError, ValueError):
                            continue

                    # Find the first available number. Another request may take
                    # one after the read above, so each is claimed, in order.
                    suffix = (
                        f"-{prompt_base_template.name}" if prompt_base_template else ""
                    )
                    for next_number in itertools.count(1):
                        if next_number in used_numbers:
                            continue
                        prompt_name = f"Untitled-{next_number}{suffix}"
                        if claim_prompt_name(request, org, prompt_name):
                            break
                elif not claim_prompt_name(request, org, prompt_name):
                    return self._duplicate_name_response()

                # Create the draft template with the next available number
                draft_template = PromptTemplate.objects.create(
                    name=prompt_name,
                    description=description,
                    organization=org,
                    variable_names=variable_names,
                    prompt_folder=prompt_folder,
                    created_by=request.user,
                )
                draft_template.collaborators.add(request.user)

                version_obj = PromptVersion.objects.create(
                    original_template=draft_template,
                    template_version="v1",
                    prompt_config_snapshot=prompt_config[0],
                    variable_names=variable_names,
                    output=None,
                    is_draft=is_draft,
                    metadata=metadata,
                    prompt_base_template=prompt_base_template,
                )
            # Return the draft details
            serializer = PromptHistoryExecutionSerializer(version_obj)
            response = serializer.data
            response["created_version"] = "v1"
            response["id"] = draft_template.id
            response["description"] = draft_template.description
            response["name"] = draft_template.name
            response["root_template"] = draft_template.id
            response["metadata"] = metadata if metadata else {}

            if request.headers.get("X-Api-Key") is not None:
                properties = get_mixpanel_properties(
                    user=request.user, prompt_template=draft_template
                )
                track_mixpanel_event(MixpanelEvents.SDK_PROMPT_CREATE.value, properties)

            return self._gm.success_response(response)

        except Exception as e:
            logger.exception(f"Error in creation of draft: {str(e)}")
            return self._gm.bad_request(f"Failed to create draft: {str(e)}")

    @action(detail=True, methods=["get"], url_path="evaluations")
    def retrieve_evaluations(self, request, pk):
        try:
            parent_template = self.get_object()
            show_var = request.query_params.get("show_var", "false").lower() == "true"
            show_prompts = (
                request.query_params.get("show_prompts", "false").lower() == "true"
            )
            compare = request.query_params.get("compare", "false").lower() == "true"

            versions = request.query_params.get("versions", [])

            if versions and isinstance(versions, str):
                versions = json.loads(versions)

            if not versions:
                return self._gm.bad_request(get_error_message("VERSIONS_REQUIRED"))
            if not compare and len(versions) > 1:
                return self._gm.bad_request(
                    get_error_message("SINGLE_VERSION_REQUIRED")
                )

            response = {}
            org = request_organization(request)
            if org is None:
                return self._gm.forbidden_response("Organization context is required.")
            executions = list(
                PromptVersion.objects.filter(
                    template_version__in=versions,
                    original_template=parent_template,
                    original_template__organization=org,
                    deleted=False,
                ).order_by("created_at")
            )
            all_variables = {}

            for execution in executions:
                all_variables.update(
                    normalize_prompt_variable_names(execution.variable_names)
                )

            response["variables"] = all_variables if show_var else None
            evals_used = list(
                PromptEvalConfig.objects.filter(
                    _eval_binding_scope_q(parent_template, request=request),
                    prompt_template=parent_template,
                    deleted=False,
                ).select_related("eval_template", "eval_group")
            )

            evaluation_configs = [
                {
                    "id": configuration.id,
                    "name": configuration.name,
                    "mapping": configuration.mapping,
                    "config": config_for_reader(
                        configuration.eval_template.config, request
                    ),
                    "params": params_with_defaults_for_response(
                        configuration.eval_template.config, configuration.config
                    )[1],
                    "reverse_output": configuration.eval_template.config.get(
                        "reverse_output", False
                    ),
                    "updated_at": configuration.updated_at,
                    "eval_required_keys": configuration.eval_template.config.get(
                        "required_keys", []
                    ),
                    "eval_group": (
                        configuration.eval_group.name
                        if configuration.eval_group
                        else None
                    ),
                }
                for configuration in evals_used
            ]

            for execution in executions:
                eval_output = {}
                eval_status = {}
                execution_evaluation_results = normalized_evaluation_results(
                    execution.evaluation_results
                )

                for eval_dict in evals_used:
                    if not eval_dict or not eval_dict.id:
                        continue

                    eval_result = execution_evaluation_results.get(
                        str(eval_dict.id), {}
                    )

                    if not isinstance(eval_result, dict) or not eval_result:
                        eval_status[str(eval_dict.id)] = (
                            StatusType.NOT_STARTED.value
                            if track_running_eval_count(
                                prompt_config_eval_id=str(eval_dict.id), operation="get"
                            )
                            else StatusType.RUNNING.value
                        )
                        eval_output[str(eval_dict.id)] = []
                    else:
                        eval_result = eval_result.get("results") or []
                        eval_status[str(eval_dict.id)] = (
                            StatusType.COMPLETED.value
                            if track_running_eval_count(
                                prompt_config_eval_id=str(eval_dict.id), operation="get"
                            )
                            else StatusType.RUNNING.value
                        )
                        eval_output[str(eval_dict.id)] = eval_result

                response[execution.template_version] = {
                    "output": execution.output,
                    "eval_names": evaluation_configs or [],
                    "eval_output": eval_output,
                    "eval_status": eval_status,
                    "messages": (
                        execution.prompt_config_snapshot.get("messages", [])
                        if show_prompts
                        else None
                    ),
                    "model_detail": execution.prompt_config_snapshot.get(
                        "configuration", {}
                    ).get("model_detail"),
                }

            return self._gm.success_response(response)
        except (Http404, APIException):
            raise
        except Exception as e:
            logger.exception(f"Error retrieving evaluations: {str(e)}")
            return self._gm.internal_server_error_response(
                "Failed to retrieve evaluation data"
            )

    @validated_request(request_serializer=PromptRunRequestSerializer)
    @action(detail=True, methods=["post"])
    def run_template(self, request, pk=None):
        """
        Run a prompt template with the given configuration.

        Args:
            request: HTTP request containing:
                - prompt_config: The prompt configuration
                - name: Template name (optional)
                - version: Version to run (optional)
                - variable_names: Variable values (optional)
                - source: Source of the request (optional, default: "prompt")
                - evaluation_configs: Evaluation configurations (optional)
                - is_run: Whether to run the template (optional, default: False)
                - is_sdk: Whether this is an SDK call (optional, default: False)
                - run_index: Specific index to run (optional, default: None)
                    If provided, only runs the specified index of variable_names.
                    If None, runs all indices.
        """
        try:
            parent_template = self.get_object()
            prompt_updates = request.data.get("prompt_config")
            name = request.validated_data.get("name", parent_template.name)
            version_to_run = request.data.get("version")
            variable_names = normalize_prompt_variable_names(
                request.validated_data.get("variable_names", {})
            )
            source = request.data.get("source", "prompt")
            evaluation_configs = request.data.get("evaluation_configs", [])
            is_run = _requested_run(request.validated_data.get("is_run", False))
            run_index = request.data.get("run_index", None)
            org = request_organization(request)
            if org is None:
                return self._gm.forbidden_response("Organization context is required.")
            placeholders = request.validated_data.get("placeholders", {})
            from_agent = getattr(request, "mcp_response", False)
            if from_agent:
                input_error = _agent_run_input_error(prompt_updates, variable_names)
                if not input_error and prompt_updates:
                    input_error = _agent_messages_error(prompt_updates)
                if input_error:
                    return self._gm.bad_request(input_error)

            # A run that does not rename the prompt must also work for a prompt
            # that already shares its name with another one.
            renamed = name != parent_template.name
            if renamed and prompt_name_taken(
                request, org, name, exclude_id=parent_template.id
            ):
                return self._duplicate_name_response()

            executions = list(
                PromptVersion.objects.filter(
                    original_template=parent_template,
                    original_template__organization=org,
                    deleted=False,
                )
                .defer("output", "metadata", "evaluation_results")
                .order_by("created_at")
            )
            parent_bindings = stored_binding_map(parent_template.placeholders)
            version_bindings = [
                stored_binding_map(row.placeholders) for row in executions
            ]
            try:
                validate_placeholder_bindings(
                    placeholders, [parent_bindings, *version_bindings]
                )
            except PlaceholderValidationError as exc:
                logger.warning("Invalid request prompt placeholders", reason=str(exc))
                return self._gm.bad_request({"placeholders": [str(exc)]})

            # Null behaves like omission, but the dataset save modal stores [] as sent.
            if placeholders is None:
                placeholders = {}
            execution_map = {obj.template_version: obj for obj in executions}
            # An agent that sends new text and an empty object says that the text has
            # no variables. The saved rows would run it once for each of them.
            cleared = bool(
                from_agent
                and prompt_updates
                and isinstance(request.data.get("variable_names"), dict)
                and not variable_names
            )
            if from_agent:
                if not executions:
                    return self._gm.bad_request(
                        "This prompt has no version yet. Call get_prompt_template once "
                        "to create the draft v1, then call run_prompt again."
                    )
                if not version_to_run and executions[-1].is_draft:
                    # Name the latest draft, so that what the agent leaves out keeps
                    # its saved value instead of being cleared.
                    version_to_run = executions[-1].template_version
                # What the agent leaves out is taken from this version.
                base = execution_map.get(version_to_run) or executions[-1]
            if from_agent and is_run == "prompt":
                row_values = variable_names
                if not row_values and not cleared:
                    row_values = normalize_prompt_variable_names(base.variable_names)
                row_count = max(
                    (len(values) for values in row_values.values()), default=1
                )
                if not row_count:
                    return self._gm.bad_request(
                        "The prompt variables have no values "
                        f"({', '.join(row_values)}), so there is no row to run. Send "
                        "variable_names with a value for each variable."
                    )
                if run_index is not None and int(run_index) >= row_count:
                    return self._gm.bad_request(
                        f"run_index {run_index} is out of range: variable_names has "
                        f"{row_count} row(s), counted from 0."
                    )
            all_variables = {}
            all_placeholders = {}
            for execution, bindings in zip(executions, version_bindings, strict=True):
                all_variables.update(
                    normalize_prompt_variable_names(execution.variable_names)
                )
                all_placeholders.update(bindings)
            all_variables.update(variable_names)
            if (
                not all_variables
                and isinstance(parent_template.variable_names, list)
                and any(
                    row.variable_names and isinstance(row.variable_names, list)
                    for row in executions
                )
            ):
                # Only names are stored, no values: the template keeps its names.
                all_variables = parent_template.variable_names  # type: ignore[assignment]
            if placeholders:
                all_placeholders.update(placeholders)

            named_draft = None
            if version_to_run:
                execution = execution_map.get(version_to_run)
                if not execution:
                    return self._gm.bad_request(get_error_message("VERSION_NOT_EXIST"))
                if is_run:
                    try:
                        is_sdk_run = request.headers.get("X-Api-Key") is not None
                        is_api_or_sdk_run = is_sdk_run or bool(
                            request.validated_data.get("is_sdk")
                        )
                        if is_sdk_run:
                            properties = get_mixpanel_properties(
                                user=request.user,
                                is_run=is_run,
                                prompt_template=parent_template,
                            )
                            track_mixpanel_event(
                                MixpanelEvents.SDK_PROMPT_RUN.value, properties
                            )
                        if prompt_updates and _contains_truncation_marker(
                            prompt_updates
                        ):
                            return self._gm.bad_request(
                                "prompt_config contains truncated preview text; "
                                "provide the complete prompt configuration."
                            )
                        update_fields = ["updated_at"]
                        forked_from_committed = False
                        pending_run_id = None
                        with transaction.atomic():
                            parent_template = PromptTemplate.objects.select_for_update(
                                of=("self",), no_key=True
                            ).get(pk=parent_template.pk)
                            execution = PromptVersion.objects.select_for_update(
                                of=("self",), no_key=True
                            ).get(pk=execution.pk, original_template=parent_template)
                            if (
                                not execution.is_draft
                                and prompt_updates
                                and prompt_updates[0]
                                != execution.prompt_config_snapshot
                            ):
                                snapshot = deepcopy(prompt_updates[0])
                                inputs = {
                                    "variable_names": (
                                        {}
                                        if cleared
                                        else variable_names
                                        or prompt_variable_names_answer(
                                            execution.variable_names
                                        )
                                        or {}
                                    ),
                                    "placeholders": placeholders
                                    or execution.placeholders,
                                    "evaluation_configs": evaluation_configs
                                    or execution.evaluation_configs,
                                }
                                fork = None
                                if is_api_or_sdk_run:
                                    fork = _find_reusable_committed_fork(
                                        execution,
                                        snapshot,
                                        run_index=run_index,
                                        inputs=inputs,
                                    )
                                if fork is None:
                                    execution = _create_next_prompt_draft(
                                        parent_template,
                                        _request_organization_id(request),
                                        is_draft=True,
                                        prompt_config_snapshot=snapshot,
                                        commit_message=(
                                            None if is_api_or_sdk_run else ""
                                        ),
                                        **inputs,
                                    )
                                else:
                                    execution = fork
                                    for field, value in inputs.items():
                                        setattr(execution, field, value)
                                    update_fields.extend(inputs)
                                version_to_run = execution.template_version
                                forked_from_committed = True
                            else:
                                if execution.is_draft and prompt_updates:
                                    execution.prompt_config_snapshot = prompt_updates[0]
                                    update_fields.append("prompt_config_snapshot")
                                if variable_names or cleared:
                                    execution.variable_names = variable_names
                                    update_fields.append("variable_names")
                                if placeholders:
                                    execution.placeholders = placeholders
                                if evaluation_configs:
                                    execution.evaluation_configs = evaluation_configs
                                if execution.is_draft or not is_api_or_sdk_run:
                                    if placeholders:
                                        update_fields.append("placeholders")
                                    if evaluation_configs:
                                        update_fields.append("evaluation_configs")

                            if is_run == "prompt" and run_index is None:
                                execution.output = []
                                execution.metadata = []
                                pending_run_id = uuid.uuid4().hex
                            elif is_run == "prompt" and from_agent:
                                # An agent polls at once: it must not take the row's
                                # old answer, or "not_run", for the result.
                                pending_run_id = uuid.uuid4().hex

                            # Polling counts template rows, while evaluations pair
                            # version rows with the output saved by the worker.
                            template_fields = ["variable_names", "updated_at"]
                            if (
                                is_api_or_sdk_run
                                and not execution.is_draft
                                and not forked_from_committed
                            ):
                                # Keep placeholder and evaluator overrides local
                                # to this run. Older columns must not add rows.
                                parent_template.variable_names = (
                                    execution.variable_names
                                )
                            else:
                                parent_template.variable_names = all_variables
                                parent_template.placeholders = all_placeholders
                                template_fields.append("placeholders")
                            parent_template.save(update_fields=template_fields)
                            execution.save(update_fields=update_fields)
                            if run_index is None:
                                _mark_prompt_run_started(execution)

                        pending_key = (
                            f"prompt_template_{parent_template.id}_{version_to_run}_pending_run"
                            if pending_run_id is not None
                            else None
                        )
                        if pending_key is not None:
                            try:
                                cache.set(pending_key, pending_run_id, timeout=3600)
                            except Exception:
                                logger.exception(
                                    "prompt_template_pending_run_cache_set_failed",
                                    template_id=str(parent_template.id),
                                    version=version_to_run,
                                )

                        # Use the retry helper function
                        try:
                            submit_with_retry(
                                _PROMPT_TEMPLATE_EXECUTOR,
                                self.run,
                                parent_template,
                                execution,
                                _request_organization_id(request),
                                version_to_run,
                                is_run,
                                None,
                                run_index,
                                request.workspace,
                                None,
                                pending_run_id,
                            )
                        except Exception:
                            if pending_key is not None:
                                with contextlib.suppress(Exception):
                                    if cache.get(pending_key) == pending_run_id:
                                        cache.delete(pending_key)
                            raise

                        response_payload = {
                            "prompt_config": [execution.prompt_config_snapshot],
                            "variable_names": prompt_variable_names_answer(
                                execution.variable_names
                            ),
                            "evaluation_configs": evaluation_configs,
                            "template_id": parent_template.id,
                            "placeholders": execution.placeholders,
                        }
                        if forked_from_committed:
                            response_payload["created_version"] = (
                                execution.template_version
                            )
                        if from_agent:
                            response_payload["version"] = execution.template_version
                        return self._gm.success_response(response_payload)
                    except Exception as e:
                        logger.exception(f"Error in running older version: {e}")
                        return self._gm.bad_request(
                            get_error_message("UNABLE_TO_RUN_TEMPLATE").format(
                                parent_template.name
                            )
                        )

                if execution.is_draft:
                    # Remember the target, not the decision to edit it in place.
                    named_draft = execution

            if source == "dataset" and named_draft is None:
                next_version = get_next_version_number(
                    parent_template.id,
                    org.id,
                )

                try:
                    PromptVersion.objects.create(
                        original_template=parent_template,
                        template_version=f"v{next_version}",
                        prompt_config_snapshot=(
                            prompt_updates[0]
                            if prompt_updates and len(prompt_updates) > 0
                            else {}
                        ),
                        variable_names=variable_names,
                        evaluation_configs=evaluation_configs,
                        placeholders=placeholders,
                        output=None,
                    )

                except Exception as e:
                    # Handle potential duplicate version error
                    if "unique" in str(e).lower() or "duplicate" in str(e).lower():
                        time.sleep(0.5)
                        # Retry with a fresh version number
                        next_version = get_next_version_number(
                            parent_template.id,
                            org.id,
                        )
                        PromptVersion.objects.create(
                            original_template=parent_template,
                            template_version=f"v{next_version}",
                            prompt_config_snapshot=(
                                prompt_updates[0]
                                if prompt_updates and len(prompt_updates) > 0
                                else {}
                            ),
                            variable_names=variable_names,
                            evaluation_configs=evaluation_configs,
                            placeholders=placeholders,
                            output=None,
                        )
                    else:
                        raise e

                return self._gm.success_response(
                    {
                        "prompt_config": prompt_updates,
                        "variable_names": all_variables,
                        "evaluation_configs": evaluation_configs,
                        # "status": parent_template.status,
                        "template_id": parent_template.id,
                        "created_version": f"v{next_version}",
                        "prompt_name": parent_template.name,
                        "placeholders": all_placeholders,
                    }
                )

            if version_to_run and named_draft is None and executions[-1].is_draft:
                # The named version is committed, so the latest draft is a
                # different version. Saving the request over it would silently
                # replace that draft with another version's content.
                return self._gm.bad_request(
                    get_error_message("ONLY_DRAFT_VERSIONS_UPDATABLE")
                )

            candidate = named_draft or executions[-1]
            with transaction.atomic():
                if renamed and not claim_prompt_name(
                    request, org, name, exclude_id=parent_template.id
                ):
                    return self._duplicate_name_response()
                parent_template = PromptTemplate.objects.select_for_update(
                    of=("self",), no_key=True
                ).get(pk=parent_template.pk)
                target = PromptVersion.objects.select_for_update().get(
                    pk=candidate.pk, original_template=parent_template
                )
                edited_named_draft = named_draft is not None and target.is_draft
                if edited_named_draft:
                    # An omitted field keeps the saved value; a field that
                    # is sent, even empty, replaces it.
                    fields = {}
                    if prompt_updates:
                        fields["prompt_config_snapshot"] = prompt_updates[0]
                    if "variable_names" in request.data:
                        fields["variable_names"] = variable_names
                    if "evaluation_configs" in request.data:
                        fields["evaluation_configs"] = evaluation_configs
                    if placeholders:
                        fields["placeholders"] = placeholders
                else:
                    fields = {
                        "prompt_config_snapshot": prompt_updates[0],
                        "variable_names": variable_names,
                        "evaluation_configs": evaluation_configs,
                        "placeholders": placeholders,
                    }
                    if from_agent:
                        fields["variable_names"] = (
                            {}
                            if cleared
                            else variable_names
                            or prompt_variable_names_answer(base.variable_names)
                            or {}
                        )
                        fields["evaluation_configs"] = (
                            evaluation_configs or base.evaluation_configs
                        )
                        fields["placeholders"] = placeholders or base.placeholders
                if target.is_draft:
                    for field, value in fields.items():
                        setattr(target, field, value)
                    target.save(update_fields=[*fields, "updated_at"])
                else:
                    target = _create_next_prompt_draft(
                        parent_template,
                        _request_organization_id(request),
                        is_draft=not bool(is_run),
                        **fields,
                    )

                if renamed and not edited_named_draft:
                    parent_template.name = name
                parent_template.collaborators.add(request.user)
                parent_template.variable_names = all_variables
                parent_template.placeholders = all_placeholders
                parent_template.save()

            if edited_named_draft:
                saved_payload = {
                    "prompt_config": [target.prompt_config_snapshot],
                    "variable_names": prompt_variable_names_answer(
                        target.variable_names
                    ),
                    "evaluation_configs": target.evaluation_configs,
                    "template_id": parent_template.id,
                    "placeholders": target.placeholders,
                }
                if from_agent:
                    saved_payload["version"] = target.template_version
                return self._gm.success_response(saved_payload)

            target_execution = target
            version_to_return = target.template_version

            if is_run:
                pending_run_id = None
                if run_index is None:
                    _mark_prompt_run_started(target_execution)
                elif is_run == "prompt" and from_agent:
                    pending_run_id = uuid.uuid4().hex
                    with contextlib.suppress(Exception):
                        cache.set(
                            f"prompt_template_{parent_template.id}_"
                            f"{version_to_return}_pending_run",
                            pending_run_id,
                            timeout=3600,
                        )
                submit_with_retry(
                    _PROMPT_TEMPLATE_EXECUTOR,
                    self.run,
                    parent_template,
                    target_execution,
                    _request_organization_id(request),
                    version_to_return,
                    is_run,
                    None,
                    run_index,
                    request.workspace,
                    None,
                    pending_run_id,
                )

            if from_agent:
                # What this version holds, not what any version of the prompt held.
                all_variables = prompt_variable_names_answer(target.variable_names)
                evaluation_configs = target.evaluation_configs
                all_placeholders = target.placeholders or {}
            return self._gm.success_response(
                {
                    "prompt_config": prompt_updates,
                    "variable_names": all_variables,
                    "evaluation_configs": evaluation_configs,
                    "template_id": parent_template.id,
                    "version": target.template_version,
                    "placeholders": all_placeholders,
                }
            )
        except (Http404, APIException):
            raise
        except Exception as e:
            logger.exception(f"Error in running template: {str(e)}")
            return self._gm.bad_request(get_error_message("UNABLE_TO_RUN_TEMPLATE"))

    @validated_request(
        query_serializer=PromptRunStatusQuerySerializer,
        responses={200: PromptRunStatusResponseSerializer, **MODEL_HUB_ERROR_RESPONSES},
    )
    @action(detail=True, methods=["get"], url_path="get-run-status")
    def get_run_status(self, request, pk=None):
        """
        Get the current status and results of a template run
        """
        try:
            organization = getattr(request, "organization", None)
            template = get_object_or_404(
                limit_to_readable_workspace(
                    PromptTemplate.objects.filter(
                        id=pk,
                        organization=organization,
                        deleted=False,
                    ),
                    request,
                    organization=organization,
                )
            )

            template_version_qp = request.query_params.get("template_version")
            version = template_version_qp

            parent_template = getattr(template, "root_template", None) or template

            # Get associated executions
            executions = list(
                PromptVersion.objects.filter(
                    original_template=parent_template,
                    original_template__organization=organization,
                    deleted=False,
                ).order_by("-is_default", "-created_at")
            )

            if version:
                execution = next(
                    (e for e in executions if e.template_version == version), None
                )
            else:
                execution = executions[0] if executions else None
            if execution is None:
                return self._gm.not_found("Prompt version not found")
            data = PromptHistoryExecutionSerializer(execution).data
            # error_message = template.error_message if hasattr(template, 'error_message') else None,
            # Count the rows of this version, as run() does. The template holds the
            # values of all its versions, so a finished run could look unfinished.
            variable_names = normalize_prompt_variable_names(execution.variable_names)
            max_len = max(
                (len(values) for values in variable_names.values()), default=1
            )

            if not isinstance(data.get("output"), list):
                data["output"] = []

            # Resolve which version we are interested in for cache lookup
            version_to_use = (
                version
                or getattr(execution, "template_version", None)
                or getattr(execution, "templateVersion", None)
            )

            stored_metadata = (
                execution.metadata if isinstance(execution.metadata, list) else []
            )
            error_message = None
            still_streaming = False
            failed_count = 0
            with contextlib.suppress(Exception):
                if cache.get(
                    f"prompt_template_{template.id}_{version_to_use}_pending_run"
                ):
                    still_streaming = True
            for i in range(max_len):
                cache_key = (
                    f"prompt_template_{template.id}_{version_to_use}_run_prompt_{i}"
                )
                cached_data = cache.get(cache_key)

                if cached_data:
                    output = cached_data.get("response")
                    last_chunk_pos = cached_data.get("last_chunk_pos")

                    data["output"].append(output)
                    data["last_chunk_pos"] = last_chunk_pos
                    if cached_data.get("error"):
                        error_message = cached_data.get("error")
                        failed_count += 1

                    # Any cache entry means that iteration is still streaming
                    still_streaming = True

                elif i < len(stored_metadata) and isinstance(stored_metadata[i], dict):
                    stored_err = stored_metadata[i].get("error")
                    if stored_err:
                        error_message = stored_err
                        failed_count += 1

            run_error_key = f"prompt_template_{template.id}_{version_to_use}_run_error"
            cached_run_error = cache.get(run_error_key)
            if cached_run_error and not error_message:
                error_message = cached_run_error

            persisted_state = _reap_stale_prompt_run_if_needed(
                execution,
                still_streaming=still_streaming,
                has_output=bool(data["output"]),
            )
            if persisted_state is not None:
                persisted_status = persisted_state.get("status")
                persisted_error = persisted_state.get("error")
                if persisted_error and not error_message:
                    error_message = persisted_error
            else:
                persisted_status = None

            run_status = getattr(template, "status", None) or getattr(
                execution, "status", None
            )
            from_agent = getattr(request, "mcp_response", False)
            if from_agent:
                # The serializer shows the template's latest values, which can
                # belong to another version than these outputs.
                data["variable_names"] = prompt_variable_names_answer(
                    execution.variable_names
                )
            # Other callers keep "running": an SDK that polls until the status
            # changes would stop before a run of a single row has begun.
            if (
                from_agent
                and not data["output"]
                and not stored_metadata
                and persisted_state is None
                and not still_streaming
                and not error_message
            ):
                run_status = "not_run"
            elif not still_streaming and failed_count > 0:
                run_status = "failed" if failed_count >= max_len else "partial"
            elif not still_streaming and persisted_status == "failed":
                run_status = "failed"
            elif run_status is None:
                if error_message and not still_streaming:
                    run_status = "failed"
                else:
                    # A run from before a plain value was one row saved an answer
                    # for each of its characters. It is finished, too.
                    finished = not still_streaming and len(data["output"]) >= max_len
                    run_status = "completed" if finished else "running"

            return self._gm.success_response(
                {
                    "status": run_status,
                    "error_message": error_message,
                    "executions_result": data,
                }
            )
        except (Http404, APIException):
            raise
        except Exception as e:
            logger.exception(f"Error in getting run status: {str(e)}")
            return self._gm.bad_request(get_error_message("UNABLE_TO_GET_RUN_STATUS"))

    def run(
        self,
        template,
        execution,
        organization_id,
        version_to_run,
        is_run=None,
        is_sdk=False,
        run_index=None,
        workspace=None,
        ws_manager=None,
        pending_run_id=None,
    ):
        try:
            close_old_connections()
            organization = Organization.objects.get(
                id=_coerce_organization_id(organization_id)
            )
        except Organization.DoesNotExist:
            organization = None

        if not ws_manager:
            ws_manager = get_websocket_manager(organization_id)

        if is_run is True:
            is_run = "prompt"

        # Notify UI that process has started and all inputs will be associated with this session UUID
        if not is_sdk:
            total_iterations = (
                1
                if run_index is not None
                else max(
                    (
                        len(values)
                        for values in normalize_prompt_variable_names(
                            execution.variable_names
                        ).values()
                    ),
                    default=1,
                )
            )
            ws_manager.notify_process_started(
                template_id=str(template.id),
                version=(
                    version_to_run if version_to_run else execution.template_version
                ),
                execution_id=str(execution.id) if execution else None,
                run_index=run_index,
                process_type="run_prompt" if is_run == "prompt" else "run_evaluation",
                total_iterations=total_iterations,
            )

        def run_error_result(message):
            effective_ver = (
                version_to_run if version_to_run else execution.template_version
            )
            cache.set(
                f"prompt_template_{template.id}_{effective_ver}_run_error",
                message,
                timeout=3600,
            )
            _mark_prompt_run_failed(execution, message)
            if not is_sdk:
                ws_manager.send_error_message(
                    template_id=str(template.id),
                    version=effective_ver,
                    error=message,
                    result_index=run_index if run_index is not None else 0,
                    num_results=1,
                )
            return {"responses": [message], "evaluations": [None]}

        try:
            responses = []
            value_infos = []
            all_evaluations = {}  # Changed to dict instead of list

            # for config in configs:

            variable_names = normalize_prompt_variable_names(execution.variable_names)
            config = execution.prompt_config_snapshot
            max_len = max(
                (len(values) for values in variable_names.values()), default=1
            )
            try:
                parsed_placeholder_messages = parse_placeholder_bindings(
                    execution.placeholders
                )
            except PlaceholderValidationError as exc:
                logger.warning(
                    "Invalid stored prompt placeholders",
                    template_id=str(template.id),
                    version_id=str(execution.id),
                    reason=str(exc),
                )
                return run_error_result(str(exc))

            # If run_index is specified, only process that specific index
            # Otherwise, process all indices
            indices_to_process = (
                [run_index] if run_index is not None else range(max_len)
            )

            # If run_index is specified, validate it's within bounds
            if run_index is not None:
                if run_index < 0 or run_index >= max_len:
                    raise ValueError(
                        f"run_index {run_index} is out of bounds. Valid range: 0 to {max_len - 1}"
                    )

            # Initialize responses and value_infos for indexed runs (including
            # first runs with no prior output) so index assignment never fails.
            if run_index is not None:
                responses = _prepare_result_slots(execution.output, max_len)
                value_infos = _prepare_result_slots(execution.metadata, max_len)
            else:
                responses = []
                value_infos = []

            effective_version = (
                version_to_run if version_to_run else execution.template_version
            )
            run_error_key = (
                f"prompt_template_{template.id}_{effective_version}_run_error"
            )
            cache.delete(run_error_key)

            def stopped_streaming():
                return (
                    is_run == "prompt"
                    and not is_sdk
                    and _run_was_stopped(ws_manager, template.id, effective_version)
                )

            def leave_stopped_row(index, response, row_metadata):
                # The run that replaced this one saves the rows itself.
                if ws_manager.was_superseded() is not True:
                    _save_stopped_row(execution, index, response, row_metadata, max_len)
                ws_manager.cleanup_streaming_data_for_indices(
                    template_id=str(template.id),
                    version=execution.template_version,
                    min_index=index,
                    max_index=index + 1,
                )

            for i in indices_to_process:
                if stopped_streaming():
                    leave_stopped_row(i, "", {})
                    break

                # Map the current index to the variable values
                variable_combination = {
                    key: values[i] if i < len(values) else None
                    for key, values in variable_names.items()
                }
                row_metadata = None
                try:
                    # Replace variables and get the response for this index
                    prompt_messages = config.get("messages").copy() or []
                    if parsed_placeholder_messages:
                        prompt_messages[:0] = parsed_placeholder_messages

                    model_name = config.get("configuration", {}).get("model")
                    if is_run == "prompt" and _messages_have_media(prompt_messages):
                        _ensure_prompt_model_available(
                            model_name,
                            organization_id=organization_id,
                            workspace_id=workspace.id if workspace else None,
                        )

                    messages_with_replacement = replace_variables(
                        prompt_messages,
                        variable_combination,
                        model_name,
                        template_format=resolve_prompt_template_format(config),
                    )
                    messages_with_replacement = remove_empty_text_from_messages(
                        messages_with_replacement
                    )
                    tools = config.get("configuration", {}).get("tools", [])
                    tools_to_send = []
                    for tool in tools:
                        tool_config = tool.get("config")
                        if tool_config:
                            tools_to_send.append(
                                openai_tool_envelope(
                                    tool.get("name"),
                                    tool.get("description"),
                                    tool_config,
                                )
                            )

                    run_prompt = RunPrompt(
                        model=config.get("configuration", {}).get("model"),
                        organization_id=organization_id,
                        messages=messages_with_replacement,
                        temperature=config.get("configuration", {}).get("temperature"),
                        frequency_penalty=config.get("configuration", {}).get(
                            "frequency_penalty"
                        ),
                        presence_penalty=config.get("configuration", {}).get(
                            "presence_penalty"
                        ),
                        max_tokens=config.get("configuration", {}).get("max_tokens"),
                        top_p=config.get("configuration", {}).get("top_p"),
                        response_format=config.get("configuration", {}).get(
                            "response_format"
                        ),
                        tool_choice=config.get("configuration", {}).get("tool_choice"),
                        tools=tools_to_send,
                        output_format=config.get("configuration", {}).get(
                            "output_format"
                        ),
                        ws_manager=ws_manager,
                        workspace_id=workspace.id if workspace else None,
                        run_id=str(execution.id) if execution else None,
                        source="prompt_playground",
                    )

                    # Get the response and value info
                    if is_run == "prompt":
                        response, value_info = run_prompt.litellm_response(
                            not is_sdk,
                            template.id,
                            (
                                version_to_run
                                if version_to_run
                                else execution.template_version
                            ),
                            i,
                            max_len,
                            "run_prompt",
                        )
                        metadata = value_info.get("metadata", {})
                        row_metadata = metadata
                        token_config = metadata.get("usage", {})
                        # print("old token config is here:",token_config)
                        token_config = {
                            "input_tokens": token_config.get("total_tokens", 0)
                        }
                        # print("token config is here:",token_config)
                        if organization:
                            if log_and_deduct_cost_for_api_request is not None:
                                prompt_log = log_and_deduct_cost_for_api_request(
                                    organization,
                                    APICallTypeChoices.PROMPT_BENCH.value,
                                    config=token_config,
                                    source="run_prompt_gen",
                                    workspace=workspace,
                                )
                                # This row is created *after* the provider answered.
                                # A denial already has a terminal status of its own.
                                if (
                                    prompt_log
                                    and prompt_log.status
                                    == APICallStatusChoices.PROCESSING.value
                                ):
                                    prompt_log.status = (
                                        APICallStatusChoices.SUCCESS.value
                                    )
                                    try:
                                        prompt_log.save(
                                            update_fields=["status", "updated_at"]
                                        )
                                    except Exception as exc:  # noqa: BLE001 - the run is done
                                        logger.warning(
                                            "prompt_usage_status_not_saved",
                                            error_type=type(exc).__name__,
                                        )

                            # Dual-write: emit usage event for new billing system
                            try:
                                try:
                                    from ee.usage.schemas.events import UsageEvent
                                except ImportError:
                                    UsageEvent = None
                                try:
                                    from ee.usage.services.emitter import emit
                                except ImportError:
                                    emit = None

                                if emit is not None and UsageEvent is not None:
                                    emit(
                                        UsageEvent(
                                            event_id=single_run_event_id(),
                                            org_id=str(organization.id),
                                            event_type=APICallTypeChoices.PROMPT_BENCH.value,
                                            properties={
                                                "source": "run_prompt_gen",
                                                "source_id": str(template.id),
                                                "workspace_id": str(
                                                    getattr(workspace, "id", None) or ""
                                                ),
                                            },
                                        )
                                    )
                            except Exception:
                                pass  # Metering failure must not break the action

                        if run_index is not None:
                            # Update specific index
                            responses[i] = response
                            value_infos[i] = value_info.get("metadata")
                        else:
                            # Append for all indices
                            responses.append(response)
                            value_infos.append(value_info.get("metadata"))
                        execution.metadata = value_infos
                        execution.output = responses
                        execution.is_draft = False

                except UnavailableModelError as exc:
                    logger.warning("prompt_model_unavailable", result_index=i)
                    message = unavailable_model_message(exc.model_name)
                    cache.set(run_error_key, message, timeout=3600)
                    if not is_sdk:
                        ws_manager.send_error_message(
                            template_id=str(template.id),
                            version=execution.template_version,
                            error=message,
                            result_index=i,
                            num_results=max_len,
                        )
                    if run_index is not None:
                        responses[i] = message
                        value_infos[i] = {"error": message}
                    else:
                        responses.append(message)
                        value_infos.append({"error": message})
                    execution.output = responses
                    execution.metadata = value_infos
                    execution.is_draft = False
                    execution.updated_at = timezone.now()
                except RunPromptValidationError as exc:
                    logger.warning("prompt_validation_error", result_index=i)
                    message = str(exc)
                    cache.set(run_error_key, message, timeout=3600)
                    if not is_sdk:
                        ws_manager.send_error_message(
                            template_id=str(template.id),
                            version=execution.template_version,
                            error=message,
                            result_index=i,
                            num_results=max_len,
                        )
                    if run_index is not None:
                        responses[i] = message
                        value_infos[i] = {"error": message}
                    else:
                        responses.append(message)
                        value_infos.append({"error": message})
                    execution.output = responses
                    execution.metadata = value_infos
                    execution.is_draft = False
                    execution.updated_at = timezone.now()
                except Exception as e:
                    if _is_expected_row_failure(e):
                        # Handled: stored as the row's output and sent to the UI.
                        logger.warning("Error for index", index=i, error=str(e))
                    else:
                        logger.exception("Error for index", index=i)
                    from model_hub.utils.run_prompt_errors import (
                        safe_prompt_run_error,
                    )

                    safe_error = safe_prompt_run_error(e)
                    cache.set(run_error_key, safe_error, timeout=3600)
                    if not is_sdk:
                        ws_manager.send_error_message(
                            template_id=str(template.id),
                            version=execution.template_version,
                            error=safe_error,
                            result_index=i,
                            num_results=max_len,
                        )
                    if run_index is not None:
                        # Update specific index with error
                        responses[i] = safe_error
                        value_infos[i] = {"error": safe_error}
                    else:
                        # Append error for all indices
                        responses.append(safe_error)
                        value_infos.append({"error": safe_error})
                    execution.output = responses
                    execution.metadata = value_infos
                    execution.is_draft = False
                    execution.updated_at = timezone.now()

                # A finished row has metadata. Without it the stop cut the row
                # short, or the row failed after the stop.
                if not row_metadata and stopped_streaming():
                    leave_stopped_row(i, responses[i], value_infos[i])
                    break

                if run_index is not None:
                    with transaction.atomic():
                        locked = (
                            PromptVersion.no_workspace_objects.select_for_update().get(
                                pk=execution.pk
                            )
                        )
                        locked_output = (
                            list(locked.output)
                            if isinstance(locked.output, list)
                            else ([locked.output] if locked.output else [])
                        )
                        locked_metadata = (
                            list(locked.metadata)
                            if isinstance(locked.metadata, list)
                            else ([locked.metadata] if locked.metadata else [])
                        )
                        while len(locked_output) < max_len:
                            locked_output.append(None)
                        while len(locked_metadata) < max_len:
                            locked_metadata.append(None)
                        locked_output[i] = responses[i]
                        locked_metadata[i] = value_infos[i]
                        locked.output = locked_output
                        locked.metadata = locked_metadata
                        locked.is_draft = False
                        locked.updated_at = timezone.now()
                        locked.save(
                            update_fields=[
                                "output",
                                "is_draft",
                                "updated_at",
                                "metadata",
                            ]
                        )
                        execution.output = locked_output
                        execution.metadata = locked_metadata
                        execution.is_draft = False
                else:
                    execution.save(
                        update_fields=["output", "is_draft", "updated_at", "metadata"]
                    )
                # Clean up cache data for all indices using WebSocket manager
                if run_index is not None:
                    # Clean up only the specific index
                    ws_manager.cleanup_streaming_data_for_indices(
                        template_id=str(template.id),
                        version=execution.template_version,
                        min_index=run_index,
                        max_index=run_index + 1,
                    )
                else:
                    # Clean up all indices
                    ws_manager.cleanup_streaming_data_for_indices(
                        template_id=str(template.id),
                        version=execution.template_version,
                        max_index=max_len,
                    )

            # Send all completed message using WebSocket manager
            if not is_sdk:
                ws_manager.send_all_completed_message(
                    template_id=str(template.id), version=execution.template_version
                )

            return {"result": all_evaluations}

        except Exception as e:
            logger.exception(f"Error in run method: {e}")
            from model_hub.utils.run_prompt_errors import safe_prompt_run_error

            return run_error_result(safe_prompt_run_error(e))
        finally:
            if not is_sdk:
                with contextlib.suppress(Exception):
                    ws_manager.end_session(
                        str(template.id), version_to_run or execution.template_version
                    )
            if pending_run_id is not None:
                pending_key = (
                    f"prompt_template_{template.id}_"
                    f"{version_to_run or execution.template_version}_pending_run"
                )
                with contextlib.suppress(Exception):
                    if cache.get(pending_key) == pending_run_id:
                        cache.delete(pending_key)
            close_old_connections()

    @action(detail=True, methods=["get"], url_path="evaluation-configs")
    def get_evaluation_configs(self, request, pk=None):
        """
        Get the evaluation configurations for a specific prompt template.

        Args:
            request: HTTP request
            pk: PromptTemplate ID

        Returns:
            Response with evaluation configurations data
        """
        try:
            # Get the prompt template
            template = self.get_object()

            # Get the evaluation configs
            evaluation_configs = PromptEvalConfig.objects.filter(
                _eval_binding_scope_q(template, request=request),
                prompt_template=template,
                deleted=False,
            ).select_related("eval_template", "eval_group")

            response = []
            for config in evaluation_configs:
                function_params_schema, params = params_with_defaults_for_response(
                    config.eval_template.config,
                    config.config,
                )
                from model_hub.utils.eval_list import build_run_config_view

                run_config = build_run_config_view(config)
                response.append(
                    {
                        "id": str(config.id),
                        "eval_template_id": str(config.eval_template.id),
                        "template_id": str(config.eval_template.id),
                        "eval_type": config.eval_template.eval_type,
                        "name": config.name,
                        "mapping": config.mapping,
                        "config": config_for_reader(
                            config.eval_template.config, request
                        ),
                        "run_config": run_config,
                        "params": params,
                        "function_params_schema": function_params_schema,
                        "eval_required_keys": config.eval_template.config.get(
                            "required_keys", []
                        ),
                        "updated_at": config.updated_at.isoformat(),
                        "eval_group": (
                            config.eval_group.name if config.eval_group else None
                        ),
                        "pinned_version_id": (
                            str(config.pinned_version_id)
                            if config.pinned_version_id
                            else None
                        ),
                    }
                )

            return self._gm.success_response(
                {
                    "template_id": str(template.id),
                    "template_name": template.name,
                    "evaluation_configs": response,
                }
            )

        except Exception as e:
            logger.exception(f"Error fetching evaluation configs: {str(e)}")
            return self._gm.bad_request(
                f"Failed to fetch evaluation configurations: {str(e)}"
            )

    @action(detail=True, methods=["post"], url_path="update-evaluation-configs")
    def update_evaluation_configs(self, request, pk=None):
        """
        Add or update evaluation configurations for a PromptTemplate.

        This endpoint allows adding new evaluation configurations or updating
        existing ones in a PromptTemplate. If is_run is true, it will also
        run evaluations on specified versions (or latest version if none specified).

        Args:
            pk: PromptTemplate ID

        Returns:
            Response with updated PromptTemplate data or error message
        """
        try:
            template = self.get_object()

            serializer = SingleEvaluationConfigSerializer(data=request.data)
            if not serializer.is_valid():
                errors = parse_serialized_errors(serializer)
                return self._gm.bad_request(str(errors))

            new_config = serializer.validated_data
            eval_id = new_config.get("id")
            is_run = _requested_run(request.data.get("is_run", False))
            version_to_run = request.data.get("version_to_run", [])
            user_eval_id = request.data.get("user_eval_id")

            try:
                evaluators = visible_prompt_evaluators(template, request=request)
                eval_template = evaluators.get(id=eval_id)
            except EvalTemplate.DoesNotExist:
                return self._gm.bad_request(
                    f"Evaluation template with ID {eval_id} does not exist."
                )

            eval_name = new_config.get("name")
            name_clash_qs = PromptEvalConfig.objects.filter(
                name=eval_name, prompt_template=template, deleted=False
            )
            if user_eval_id:
                name_clash_qs = name_clash_qs.exclude(id=user_eval_id)
            if name_clash_qs.exists():
                return self._gm.bad_request(
                    get_error_message("PROMPT_EVAL_TEMPLATE_EXISTS")
                )

            new_config["eval_required_keys"] = eval_template.config.get(
                "required_keys", []
            )

            kb = None
            kb_id = new_config.get("kb_id", None)
            if kb_id:
                kb = KnowledgeBaseFile.no_workspace_objects.filter(
                    request_workspace_filter(request),
                    id=kb_id,
                    organization=template.organization,
                ).first()
                if kb is None:
                    return self._gm.bad_request("Knowledge base not found")
            normalized_config = normalize_eval_runtime_config(
                eval_template.config,
                {
                    **(new_config.get("config", {}) or {}),
                    "params": (
                        new_config.get("params", {})
                        if new_config.get("params", {})
                        else (new_config.get("config", {}) or {}).get("params", {})
                    ),
                },
            )
            pinned_version_id = new_config.get("pinned_version_id")
            if pinned_version_id:
                # The pin must be a live version of the eval template being
                # bound here; never accept a version id from another template
                # (or another organization's template).
                if not EvalTemplateVersion.objects.filter(
                    id=pinned_version_id,
                    eval_template_id=eval_template.id,
                    deleted=False,
                ).exists():
                    return self._gm.bad_request(
                        "Pinned version does not belong to this evaluation template."
                    )
            if user_eval_id:
                try:
                    with transaction.atomic():
                        prompt_eval = PromptEvalConfig.objects.select_for_update().get(
                            id=user_eval_id,
                            prompt_template=template,
                            deleted=False,
                        )
                        if prompt_eval.eval_template_id != eval_template.id:
                            _clear_binding_results(prompt_eval)
                        prompt_eval.name = eval_name
                        prompt_eval.eval_template = eval_template
                        prompt_eval.mapping = new_config.get("mapping", {})
                        prompt_eval.config = normalized_config
                        prompt_eval.kb = kb
                        prompt_eval.error_localizer = new_config.get(
                            "error_localizer", False
                        )
                        prompt_eval.pinned_version_id = pinned_version_id
                        prompt_eval.save(
                            update_fields=[
                                "name",
                                "eval_template",
                                "mapping",
                                "config",
                                "kb",
                                "error_localizer",
                                "pinned_version",
                                "updated_at",
                            ]
                        )
                except PromptEvalConfig.DoesNotExist:
                    return self._gm.bad_request(
                        f"Evaluation config with ID {user_eval_id} does not exist."
                    )
            else:
                prompt_eval = PromptEvalConfig.objects.create(
                    name=eval_name,
                    prompt_template=template,
                    eval_template=eval_template,
                    mapping=new_config.get("mapping", {}),
                    config=normalized_config,
                    user=request.user,
                    kb=kb,
                    error_localizer=new_config.get("error_localizer", False),
                    pinned_version_id=pinned_version_id,
                )

            # If is_run is true, run evaluations on specified versions
            if is_run:
                try:
                    # If no versions specified, use the latest version
                    if not version_to_run:
                        latest_version = (
                            PromptVersion.objects.filter(
                                original_template=template, deleted=False
                            )
                            .order_by("-created_at")
                            .first()
                        )
                        if latest_version:
                            version_to_run = [latest_version.template_version]

                    if version_to_run:
                        # Check if all versions exist
                        existing_versions = PromptVersion.objects.filter(
                            original_template=template,
                            template_version__in=version_to_run,
                        ).values_list("template_version", flat=True)

                        missing_versions = set(version_to_run) - set(existing_versions)
                        if missing_versions:
                            return self._gm.success_response(
                                {
                                    "message": "Evaluation configuration updated successfully but some versions do not exist",
                                    "prompt_eval_config_id": str(prompt_eval.id),
                                    "missing_versions": list(missing_versions),
                                }
                            )

                        org = request_organization(request)
                        if org is None:
                            return self._gm.forbidden_response(
                                "Organization context is required."
                            )
                        executions = PromptVersion.objects.filter(
                            original_template=template,
                            original_template__organization=org,
                            template_version__in=version_to_run,
                            deleted=False,
                        )

                        if executions.exists():
                            for execution in executions:
                                variable_names = normalize_prompt_variable_names(
                                    execution.variable_names
                                )
                                max_len = max(
                                    (len(values) for values in variable_names.values()),
                                    default=1,
                                )

                                track_running_eval_count(
                                    start=True,
                                    prompt_config_eval_id=prompt_eval.id,
                                    operation="set",
                                    num=max_len,
                                )

                            # Run evaluation using the common logic
                            _PROMPT_TEMPLATE_EXECUTOR.submit(
                                _safe_background_task(
                                    self.run_evals_task,
                                    template,
                                    executions,
                                    [str(prompt_eval.id)],
                                    None,
                                    user_id=str(request.user.id),
                                )
                            )
                            return self._gm.success_response(
                                {
                                    "message": "Evaluation configuration updated successfully and evaluation started",
                                    "prompt_eval_config_id": str(prompt_eval.id),
                                    "versions": version_to_run,
                                }
                            )
                        else:
                            return self._gm.success_response(
                                {
                                    "message": "Evaluation configuration updated successfully. No valid versions available to run evaluations on.",
                                    "prompt_eval_config_id": str(prompt_eval.id),
                                }
                            )
                    else:
                        return self._gm.success_response(
                            {
                                "message": "Evaluation configuration updated successfully. No versions available to run evaluations on.",
                                "prompt_eval_config_id": str(prompt_eval.id),
                            }
                        )
                except Exception as e:
                    logger.exception(
                        f"Error starting evaluation after config creation: {str(e)}"
                    )
                    return self._gm.success_response(
                        {
                            "message": "Evaluation configuration updated successfully but failed to start evaluation",
                            "prompt_eval_config_id": str(prompt_eval.id),
                            "error": str(e),
                        }
                    )

            return self._gm.success_response(
                {
                    "message": "Evaluation configuration updated successfully",
                    "prompt_eval_config_id": str(prompt_eval.id),
                    "pinned_version_id": (
                        str(prompt_eval.pinned_version_id)
                        if prompt_eval.pinned_version_id
                        else None
                    ),
                }
            )

        except Exception as e:
            logger.exception(f"Error updating evaluation configs: {str(e)}")
            return self._gm.bad_request(
                f"Failed to update evaluation configurations: {str(e)}"
            )

    @action(detail=True, methods=["delete"], url_path="delete-evaluation-config")
    def delete_evaluation_config(self, request, pk=None):
        """
        Delete an evaluation configuration by name from a PromptTemplate.

        This endpoint allows removing an evaluation configuration from a PromptTemplate
        based on its unique name.

        Args:
            pk: PromptTemplate ID

        Returns:
            Response with updated PromptTemplate data or error message
        """
        try:
            org = request_organization(request)
            if org is None:
                return self._gm.forbidden_response("Organization context is required.")
            template = PromptTemplate.objects.get(
                id=pk,
                organization=org,
            )
            config_id = request.query_params.get("id")

            if not config_id:
                return self._gm.bad_request("Evaluation configuration id is required")

            try:
                eval_config = PromptEvalConfig.objects.get(
                    id=config_id, prompt_template=template
                )
                eval_config.deleted = True
                eval_config.deleted_at = timezone.now()
                eval_config.save(update_fields=["deleted", "deleted_at"])

            except PromptEvalConfig.DoesNotExist:
                return self._gm.bad_request(
                    get_error_message(
                        f"Evaluation Configuration does not exist for {config_id}"
                    )
                )

            return self._gm.success_response(
                "Evaluation configuration deleted successfully"
            )

        except Exception as e:
            logger.exception(f"Error deleting evaluation config: {str(e)}")
            return self._gm.bad_request(
                f"Failed to delete evaluation configuration: {str(e)}"
            )

    @action(
        detail=True,
        methods=["post", "delete"],
        url_path="bulk-delete-evaluation-configs",
    )
    @validated_request(
        request_serializer=BulkDeletePromptEvalConfigsRequestSerializer,
        responses={
            200: BulkDeleteUserEvalsResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
    )
    def bulk_delete_evaluation_configs(self, request, pk=None):
        """Soft-delete multiple evaluation configurations from a PromptTemplate in one transaction."""
        try:
            try:
                template = self.get_queryset().filter(id=pk).first()
            except (DjangoValidationError, ValueError):
                return self._gm.not_found("Prompt template not found")
            if not template:
                return self._gm.not_found("Prompt template not found")

            raw_ids = request.validated_data["eval_ids"]
            unique_ids = list(dict.fromkeys(str(eid) for eid in raw_ids))

            existing = list(
                PromptEvalConfig.objects.filter(
                    id__in=unique_ids,
                    prompt_template=template,
                    deleted=False,
                ).values_list("id", flat=True)
            )
            existing_set = {str(eid) for eid in existing}
            deleted_ids = [eid for eid in unique_ids if eid in existing_set]
            failed = [
                {"id": eid, "error": "Evaluation configuration not found"}
                for eid in unique_ids
                if eid not in existing_set
            ]

            if existing:
                now = timezone.now()
                with transaction.atomic():
                    PromptEvalConfig.objects.filter(
                        id__in=existing,
                        prompt_template=template,
                        deleted=False,
                    ).update(deleted=True, deleted_at=now)

            return self._gm.success_response(
                {"deleted_ids": deleted_ids, "failed": failed}
            )
        except Exception as e:
            logger.exception("Error bulk deleting evaluation configs: %s", e)
            return self._gm.internal_server_error_response(
                "Failed to delete evaluation configurations"
            )

    @action(detail=True, methods=["post"], url_path="run-evals-on-multiple-versions")
    def run_evals_on_multiple_versions(self, request, pk=None):
        try:
            org = request_organization(request)
            if org is None:
                return self._gm.forbidden_response("Organization context is required.")
            template = PromptTemplate.objects.get(
                id=pk,
                organization=org,
            )
            version_to_run = request.data.get("version_to_run", [])
            prompt_eval_config_ids = request.data.get("prompt_eval_config_ids", [])
            run_index = request.data.get("run_index", None)
            if not prompt_eval_config_ids:
                return self._gm.bad_request(
                    get_error_message("PROMPT_EVAL_CONFIG_IDS_REQUIRED")
                )

            try:
                prompt_eval_config_ids = [
                    str(UUID(str(config_id))) for config_id in prompt_eval_config_ids
                ]
            except (TypeError, ValueError):
                return self._gm.bad_request("Invalid evaluation configuration id.")

            existing_eval_configs = {
                str(config_id)
                for config_id in PromptEvalConfig.objects.filter(
                    _eval_binding_scope_q(template, request=request),
                    id__in=prompt_eval_config_ids,
                    prompt_template=template,
                    deleted=False,
                ).values_list("id", flat=True)
            }
            missing_eval_configs = [
                config_id
                for config_id in prompt_eval_config_ids
                if config_id not in existing_eval_configs
            ]
            if missing_eval_configs:
                return self._gm.bad_request(
                    "Following evaluation configurations do not exist for this prompt "
                    f"template: {', '.join(missing_eval_configs)}"
                )
            # Check if all versions exist
            # existing_versions = PromptVersion.objects.filter(
            #     original_template=template,
            #     template_version__in=version_to_run
            # ).values_list('template_version', flat=True)

            # # Convert all to strings for comparison
            # existing_eval_configs_str = set(str(eid) for eid in existing_versions)
            # prompt_eval_config_ids_str = set(str(eid) for eid in prompt_eval_config_ids)

            # missing_eval_configs = prompt_eval_config_ids_str - existing_eval_configs_str
            # if missing_eval_configs:
            #     return self._gm.bad_request(f"Following evaluation configs do not exist: {', '.join(missing_eval_configs)}")

            # Check if all PromptEvalConfig IDs exist and belong to this template
            # existing_eval_configs = PromptEvalConfig.objects.filter(
            #     id__in=prompt_eval_config_ids,
            #     prompt_template=template,
            #     deleted=False
            # ).values_list('id', flat=True)

            # missing_eval_configs = set(prompt_eval_config_ids) - set(existing_eval_configs)
            # if missing_eval_configs:
            #     return self._gm.bad_request(f"Following evaluation configs do not exist: {', '.join(missing_eval_configs)}")

            executions = list(
                PromptVersion.objects.filter(
                    original_template=template,
                    original_template__organization=org,
                    template_version__in=version_to_run,
                    deleted=False,
                )
            )

            # Check the whole selection before changing any counters or results.
            if run_index is not None and (type(run_index) is not int or run_index < 0):
                return self._gm.bad_request("Invalid result index.")
            if not executions or {e.template_version for e in executions} != set(
                version_to_run
            ):
                return self._gm.bad_request("Prompt version not found.")
            # Compared versions may have different numbers of variable rows. A row that a
            # version does not have would stay "Running" for ever.
            selected = []
            has_answer = False
            for execution in executions:
                variable_names = normalize_prompt_variable_names(
                    execution.variable_names
                )
                count = max(
                    (len(values) for values in variable_names.values()), default=1
                )
                if not count or (run_index is not None and run_index >= count):
                    continue
                selected.append(execution)
                indices = range(count) if run_index is None else [run_index]
                has_answer |= any(_prompt_has_answer(execution, i) for i in indices)
            if not selected and run_index is not None:
                return self._gm.bad_request(
                    f"Row {run_index} does not exist: these versions have fewer rows."
                )
            if not has_answer:
                return self._gm.bad_request(
                    "Run the prompt before evaluating it. None of the selected rows has an answer."
                )
            executions = selected

            for execution in executions:  # prompt template versions
                # Initialize evaluation results atomically
                with transaction.atomic():
                    execution = (
                        PromptVersion.no_workspace_objects.select_for_update().get(
                            pk=execution.pk
                        )
                    )
                    eval_results = execution.evaluation_results or {}
                    variable_names = normalize_prompt_variable_names(
                        execution.variable_names
                    )
                    max_len = max(
                        (len(values) for values in variable_names.values()), default=1
                    )

                    for prompt_eval_config_id in prompt_eval_config_ids:
                        track_running_eval_count(
                            start=True,
                            prompt_config_eval_id=prompt_eval_config_id,
                            operation="set",
                            num=1 if run_index is not None else max_len,
                        )
                        if (
                            run_index is not None
                            and str(prompt_eval_config_id) in eval_results
                            and len(eval_results[str(prompt_eval_config_id)]["results"])
                            > run_index
                        ):
                            eval_results[str(prompt_eval_config_id)]["results"][
                                run_index
                            ] = {"status": StatusType.RUNNING.value}

                        elif (
                            run_index is None
                            and str(prompt_eval_config_id) in eval_results
                            and len(eval_results[str(prompt_eval_config_id)]["results"])
                            > 0
                        ):
                            results = eval_results[str(prompt_eval_config_id)][
                                "results"
                            ]
                            for result in results:
                                result["status"] = StatusType.RUNNING.value
                            eval_results[str(prompt_eval_config_id)]["results"] = (
                                results
                            )

                    execution.evaluation_results = eval_results
                    execution.save(update_fields=["evaluation_results"])

            submit_with_retry(
                _PROMPT_TEMPLATE_EXECUTOR,
                self.run_evals_task,
                template,
                executions,
                prompt_eval_config_ids,
                run_index,
                user_id=str(request.user.id),
            )

            return self._gm.success_response("Evaluation started")

        except Exception as e:
            logger.exception(f"Error starting evaluation job: {str(e)}")
            return self._gm.bad_request(f"Failed to start evaluation job: {str(e)}")

    def run_evaluation(
        self,
        evaluation,
        response,
        messages,
        variable_combination,
        organization_id,
        template=None,
    ):
        api_call_log_row = None
        try:
            eval_template = None
            try:
                scope_template = (
                    template
                    if template is not None
                    else getattr(evaluation, "prompt_template", None)
                )
                scope_workspace = getattr(scope_template, "workspace", None)
                scope_org_id = organization_id or getattr(
                    scope_template, "organization_id", None
                )
                scope_q = visible_eval_template_q(scope_org_id, scope_workspace)
                prompt_org_id = getattr(scope_template, "organization_id", None)
                if (
                    scope_workspace is None
                    and prompt_org_id is not None
                    and str(prompt_org_id) == str(scope_org_id)
                ):
                    # A prompt with no workspace can bind its org's evals with
                    # no workspace or in an active default workspace
                    # (visible_prompt_evaluators); let those bindings run.
                    default_ws_q = Q(
                        workspace__is_default=True,
                        workspace__is_active=True,
                        workspace__organization_id=prompt_org_id,
                    )
                    scope_q |= Q(
                        Q(workspace__isnull=True) | default_ws_q,
                        organization_id=prompt_org_id,
                    )
                eval_template = EvalTemplate.no_workspace_objects.get(
                    scope_q,
                    id=evaluation.eval_template.id,
                    deleted=False,
                )

            except EvalTemplate.DoesNotExist:
                return None, {
                    "name": "Invalid Evaluation",
                    "data": None,
                    "failure": True,
                    "reason": "Invalid Evaluation ID",
                    "runtime": None,
                    "model": None,
                    "metrics": None,
                    "metadata": None,
                    "output": None,
                }

            from evaluations.engine import instance as eval_instance_module
            from evaluations.engine.version_switch import build_from_version_enabled
            from model_hub.services.eval_template_as_of import template_as_of_version

            resolved_version = None
            if build_from_version_enabled():
                org_for_resolve = (
                    Organization.objects.filter(id=organization_id).first()
                    if organization_id
                    else getattr(eval_template, "organization", None)
                )
                resolved_version = eval_instance_module.resolve_version(
                    eval_template, organization=org_for_resolve
                )
                eval_template = template_as_of_version(eval_template, resolved_version)

            futureagi_eval = (
                True
                if eval_template.config.get("eval_type_id") in FUTUREAGI_EVAL_TYPES
                else False
            )
            ws_id = getattr(template, "workspace_id", None) if template else None
            evaluation_runner = EvaluationRunner(
                eval_template.config.get("eval_type_id"),
                format_output=True,
                futureagi_eval=futureagi_eval,
                source="prompt_template",
                source_id=eval_template.id,
                organization_id=organization_id,
                workspace_id=ws_id,
            )
            evaluation_runner._resolved_version = resolved_version
            evaluation_runner.eval_template = eval_template

            # Convert messages and response into chat history format
            chat_history = []
            input_images = []  # Collect image URLs from multi-modal messages
            input_audios = []  # Collect audio URLs from multi-modal messages
            for msg in messages:
                if isinstance(msg["content"], list):
                    # Handle multi-modal content
                    text_content = " ".join(
                        item["text"]
                        for item in msg["content"]
                        if isinstance(item, dict) and "text" in item
                    )
                    chat_history.append({"role": msg["role"], "content": text_content})
                    # Extract media URLs from multi-modal content
                    if msg["role"] == "user":
                        for item in msg["content"]:
                            if isinstance(item, dict):
                                if item.get("type") == "image_url":
                                    image_url = item.get("image_url", {}).get("url", "")
                                    if image_url:
                                        input_images.append(image_url)
                                elif item.get("type") == "audio_url":
                                    audio_url = item.get("audio_url", {}).get("url", "")
                                    if audio_url:
                                        input_audios.append(audio_url)
                else:
                    chat_history.append(msg)

            # Add response as the last message
            chat_history.append({"role": "assistant", "content": response})

            # Get evaluation class and configuration
            from evaluations.engine.registry import get_eval_class

            eval_class = get_eval_class(eval_template.config.get("eval_type_id"))

            data_config = eval_template.config
            config = (
                data_config.copy()
                if evaluation.eval_template == OwnerChoices.USER.value
                else data_config.get("config", {}).copy()
            )
            config = evaluation_runner.update_config_list_values(config)
            from evaluations.engine.instance import resolve_binding_model

            eval_model = resolve_binding_model(evaluation.config, eval_template)
            eval_instance = evaluation_runner._create_eval_instance(
                config=config,
                eval_class=eval_class,
                model=eval_model,
                kb_id=str(evaluation.kb_id) if evaluation.kb_id else None,
                runtime_config=evaluation.config,
            )
            # Setup evaluation parameters using the helper method
            run_params = self._setup_eval_params(
                chat_history=chat_history,
                mappings=evaluation.mapping,
                variable_combination=variable_combination,
                input_images=input_images,
                input_audios=input_audios,
            )

            data = model_to_dict(evaluation)
            data.update(
                {
                    "description": eval_template.description,
                    "eval_tags": eval_template.eval_tags,
                    "criteria": eval_template.criteria,
                    "multi_choice": eval_template.multi_choice,
                    "choices": eval_template.choices,
                    "config": eval_template.config,
                }
            )
            prompt_queryset = (
                PromptVersion.objects.filter(original_template=template)
                .order_by("-created_at", "-template_version")
                .first()
            )
            source_config = {
                "reference_id": (
                    str(prompt_queryset.id)
                    if prompt_queryset
                    else str(eval_template.id)
                ),
                "is_futureagi_eval": futureagi_eval,
                "source": "prompt_template",
                "prompt_template_id": str(template.id),
                "prompt_version_id": str(prompt_queryset.id),
            }
            source_config.update(
                {
                    "mappings": run_params,
                    "required_keys": eval_template.config.get("required_keys", []),
                }
            )
            org = Organization.objects.get(id=organization_id)
            if log_and_deduct_cost_for_api_request is not None:
                api_call_log_row = log_and_deduct_cost_for_api_request(
                    organization=org,
                    api_call_type=APICallTypeChoices.DATASET_EVALUATION.value,
                    source="prompt_template",
                    source_id=eval_template.id,
                    config=source_config,
                    workspace=evaluation.prompt_template.workspace,
                )

                if not api_call_log_row:
                    raise ValueError(
                        "API call not allowed : Error validating the api call."
                    )

                if api_call_log_row.status != APICallStatusChoices.PROCESSING.value:
                    raise ValueError("API call not allowed : ", api_call_log_row.status)
            # Apply the shared empty-input rules so prompt-template evals
            # behave the same as dataset/playground/tracing/SDK paths.
            from model_hub.utils.eval_input_validation import (
                validate_eval_inputs,
            )

            _mapped_kwargs = evaluation_runner.map_fields(
                list(run_params.keys()), list(run_params.values())
            )
            partial_input_warning, _mapped_kwargs = validate_eval_inputs(
                eval_template,
                _mapped_kwargs,
                mapped_keys=run_params.keys(),
            )

            from model_hub.services.ground_truth_service import GroundTruthService

            GroundTruthService.inject_context(
                _mapped_kwargs,
                eval_template,
                organization_id=organization_id,
                workspace_id=ws_id,
            )

            from model_hub.utils.function_eval_params import merge_code_eval_kwargs

            _mapped_kwargs = merge_code_eval_kwargs(
                _mapped_kwargs, eval_template, evaluation.config
            )

            if getattr(eval_template, "eval_type", "") == "code":
                from evaluations.engine.preprocessing import preprocess_inputs

                _mapped_kwargs = preprocess_inputs(
                    eval_template.name,
                    _mapped_kwargs,
                    evaluator=eval_instance,
                    organization_id=organization_id,
                )

            eval_result = eval_instance.run(**_mapped_kwargs)

            from evaluations.engine.formatting import extract_raw_result

            response = extract_raw_result(eval_result, eval_template)
            response["name"] = eval_template.name
            if partial_input_warning:
                response["warnings"] = [partial_input_warning]
            metadata = response.get("metadata") or {}
            if isinstance(metadata, str):
                try:
                    metadata = json.loads(metadata)
                except Exception as e:
                    logger.exception(f"Error in parsing metadata: {str(e)}")
                    metadata = {}

            from evaluations.engine.runner import _resolve_effective_multi_choice

            effective_multi_choice = _resolve_effective_multi_choice(
                eval_instance,
                eval_template,
                runtime_config=evaluation.config,
            )
            value = evaluation_runner.format_output(
                result_data=response,
                eval_template=eval_template,
                multi_choice=effective_multi_choice,
            )

            if api_call_log_row is not None:
                config_dict = json.loads(api_call_log_row.config)
                config_dict.update(
                    {"output": {"output": value, "reason": response["reason"]}}
                )
                api_call_log_row.input_token_count = (
                    metadata.get("usage", {}).get("prompt_tokens") or 0
                )
                api_call_log_row.status = APICallStatusChoices.SUCCESS.value
                api_call_log_row.config = json.dumps(config_dict)
                api_call_log_row.save()

            # Dual-write: emit usage event for new billing system
            try:
                try:
                    from ee.usage.schemas.event_types import BillingEventType
                except ImportError:
                    BillingEventType = None
                try:
                    from ee.usage.schemas.events import UsageEvent
                except ImportError:
                    UsageEvent = None
                try:
                    from ee.usage.services.emitter import emit
                except ImportError:
                    emit = None
                try:
                    from ee.usage.utils.event_properties import token_usage_properties
                except ImportError:

                    def token_usage_properties(token_usage: Any) -> dict[str, int]:
                        return {}

                if (
                    emit is not None
                    and UsageEvent is not None
                    and BillingEventType is not None
                    # Jev is billed the one way every eval path bills it.
                    and not _emit_jev_usage(
                        eval_instance,
                        org_id=str(org.id),
                        run_id=(
                            str(api_call_log_row.log_id)
                            if api_call_log_row is not None
                            else single_run_event_id()
                        ),
                        workspace_id=ws_id,
                    )
                ):
                    is_check = is_code_check(eval_template, eval_instance)
                    event_fields = own_key_fee_event(
                        eval_instance,
                        {
                            "source": "prompt_template",
                            "source_id": str(eval_template.id),
                            "workspace_id": str(ws_id or ""),
                            **token_usage_properties(metadata.get("usage", {})),
                        },
                    )
                    if "amount" not in event_fields:
                        # The default amount is one run. The fee for a run on the
                        # customer's own key is a part of a credit, not of a run.
                        event_fields["properties"].update(
                            unit="check" if is_check else "run", count_is_runs=True
                        )
                    emit(
                        UsageEvent(
                            event_id=single_run_event_id(),
                            org_id=str(org.id),
                            event_type=(
                                BillingEventType.CODE_EVALUATOR
                                if is_check
                                else _get_billing_event_type(
                                    _get_api_call_type(
                                        eval_model or "",
                                        eval_template,
                                        evaluation.config,
                                    ),
                                    evaluator=eval_instance,
                                )
                            ),
                            **event_fields,
                        )
                    )
            except Exception:
                # Metering failure must not break the action
                logger.warning("prompt_eval_usage_event_failed", exc_info=True)

            return value, response

        except Exception as e:
            record_eval_call_error(api_call_log_row, e)
            if input_too_large_refusal(e) is not None:
                logger.warning(
                    "prompt_eval_input_too_large_not_sent",
                    error_code=INPUT_TOO_LARGE_NOT_SENT,
                )
            else:
                logger.exception(f"{e} error")
            raise

    def _setup_eval_params(
        self,
        chat_history,
        mappings,
        variable_combination,
        input_images=None,
        input_audios=None,
    ):
        """Helper method to setup evaluation parameters"""
        from model_hub.utils.eval_input_validation import NOT_GIVEN

        try:
            run_params = {}
            # "{{topic}}" still stands in the messages when nobody gave it a value.
            unfilled = {
                name.strip()
                for message in chat_history[:-1]
                for name in re.findall(r"\{\{([^{}]+)\}\}", str(message["content"]))
            }

            # Keys that expect image data from multi-modal messages
            image_keys = {"image", "input_image"}
            # Keys that expect audio data from multi-modal messages
            audio_keys = {"audio", "input_audio", "generated_audio"}

            # Combine all user messages into one content string
            user_content = "\n".join(
                [
                    message["content"]
                    for message in chat_history
                    if message["role"] == "user"
                ]
            )

            # Get the assistant's response (last message)
            assistant_response = chat_history[-1]["content"]

            for key, value in mappings.items():
                if value == "input_prompt":
                    # If the key expects media data and we have it from
                    # multi-modal messages, use the media data instead of text
                    if key in image_keys and input_images:
                        run_params[key] = input_images[0]
                    elif key in audio_keys and input_audios:
                        run_params[key] = input_audios[0]
                    else:
                        run_params[key] = (
                            user_content  # Set both "response" and "query" to user content
                        )
                elif value == "output_prompt":
                    run_params[key] = (
                        assistant_response  # Set "output" to assistant response
                    )
                else:
                    # Otherwise, treat it as a variable name and assign it directly.
                    # A variable that the prompt no longer has gives nothing.
                    run_params[key] = variable_combination.get(
                        value, "" if value in unfilled else NOT_GIVEN
                    )

            return run_params
        except Exception as e:
            logger.exception(f"Error in _setup_eval_params: {e}")
            return {}

    def _update_eval_result_atomically(
        self, execution_id, evaluation, result_data, result_index
    ):
        """
        Atomically update a specific evaluation result to prevent race conditions.

        Args:
            execution_id: ID of the PromptVersion execution
            evaluation: Binding used to compute this result
            result_data: The result data to update
            result_index: Index of the result to update
        """
        with transaction.atomic():
            # Use select_for_update to lock the row and prevent race conditions
            # Use no_workspace_objects manager to avoid the outer join issue with select_for_update
            execution = PromptVersion.no_workspace_objects.select_for_update().get(
                id=execution_id
            )

            # An edit may have replaced the evaluator while this task ran.
            # Recheck after locking the same version the edit clears.
            prompt_eval_config_id = str(evaluation.id)
            if not PromptEvalConfig.objects.filter(
                id=evaluation.id,
                prompt_template_id=execution.original_template_id,
                eval_template_id=evaluation.eval_template_id,
                deleted=False,
            ).exists():
                track_running_eval_count(
                    start=False,
                    prompt_config_eval_id=prompt_eval_config_id,
                    operation="set",
                )
                return

            # Get current evaluation results
            eval_results = execution.evaluation_results or {}

            # Update the specific result
            if str(prompt_eval_config_id) not in eval_results:
                # Initialize if not exists
                eval_results[str(prompt_eval_config_id)] = {
                    "name": "Unknown",
                    "average_score": None,
                    "results": [],
                }

            # Ensure results list is long enough
            while (
                len(eval_results[str(prompt_eval_config_id)]["results"]) <= result_index
            ):
                eval_results[str(prompt_eval_config_id)]["results"].append(
                    {"status": StatusType.COMPLETED.value}
                )

            # Update the specific result
            eval_results[str(prompt_eval_config_id)]["results"][result_index] = (
                result_data
            )

            # Save atomically
            execution.evaluation_results = eval_results
            execution.updated_at = timezone.now()
            execution.save(update_fields=["evaluation_results", "updated_at"])
            track_running_eval_count(
                start=False,
                prompt_config_eval_id=prompt_eval_config_id,
                operation="set",
            )

    def run_eval_id(
        self,
        prompt_eval_config_id,
        response,
        messages_with_replacement,
        variable_combination,
        organization_id,
        template,
        evaluation,
        eval_results,
        execution,
        run_index,
        i,
    ):
        try:
            value, eval_responses = self.run_evaluation(
                evaluation,
                response,
                messages_with_replacement,
                variable_combination,
                organization_id,
                template,
            )

            raw_metadata = eval_responses.get("metadata")
            parsed_metadata = {}
            if isinstance(raw_metadata, str):
                try:
                    loaded_metadata = json.loads(raw_metadata)
                    if isinstance(loaded_metadata, dict):
                        parsed_metadata = loaded_metadata
                except ValueError:
                    parsed_metadata = {}
            elif isinstance(raw_metadata, dict):
                parsed_metadata = raw_metadata

            usage_meta = parsed_metadata.get("usage")
            if isinstance(usage_meta, dict) and "total_tokens" in usage_meta:
                token_count = usage_meta["total_tokens"]
            else:
                token_count = parsed_metadata.get("token_count", 0)

            cost_meta = parsed_metadata.get("cost")
            result_meta = {
                "response_time_ms": eval_responses.get("runtime", 0),
                "reason": eval_responses.get("reason", ""),
                "failure": False,  # Default to False if no error
                "token_count": token_count,
            }
            if cost_meta is not None:
                result_meta["cost"] = cost_meta

            # Prepare result data
            result_data = {
                "output": eval_responses.get("output", None),
                "value": value,
                "status": StatusType.COMPLETED.value,
                "meta": result_meta,
            }

            # Use atomic update to prevent race conditions
            result_index = run_index if run_index is not None else i
            self._update_eval_result_atomically(
                execution.id, evaluation, result_data, result_index
            )

        except Exception as e:
            if input_too_large_refusal(e) is not None:
                logger.warning(
                    "prompt_eval_input_too_large_not_sent",
                    error_code=INPUT_TOO_LARGE_NOT_SENT,
                )
            else:
                logger.exception(f"Error in evaluation: {str(e)}")

            # Prepare error result data
            error_result_data = {
                "output": str(e),
                "value": None,
                "status": StatusType.ERROR.value,
                "meta": {
                    "response_time_ms": 0,
                    "reason": str(e),
                    "failure": True,  # Explicitly set failure to True for errors
                    "token_count": 0,
                },
            }

            # Use atomic update for error result too
            result_index = run_index if run_index is not None else i
            self._update_eval_result_atomically(
                execution.id, evaluation, error_result_data, result_index
            )

    def run_single_eval(
        self,
        execution,
        variable_names,
        i,
        evaluation_configs,
        organization_id,
        template,
        prompt_eval_config_ids,
        run_index,
    ):
        # The prompt can be edited after the request was accepted.
        if not _prompt_has_answer(execution, i):
            for evaluation in evaluation_configs:
                self._update_eval_result_atomically(
                    execution.id,
                    evaluation,
                    {
                        "value": None,
                        "status": StatusType.ERROR.value,
                        "meta": {
                            "reason": "Run the prompt before evaluating it.",
                            "failure": True,
                        },
                    },
                    i,
                )
            return
        # As in run(): a variable with fewer values has none for this row.
        variable_combination = {
            key: values[i] if i < len(values) else None
            for key, values in normalize_prompt_variable_names(variable_names).items()
        }
        try:
            # Replace variables and get the response for this index
            config = execution.prompt_config_snapshot
            messages_with_replacement = replace_variables(
                config.get("messages"),
                variable_combination,
                model_name=config.get("configuration", {}).get("model"),
                template_format=resolve_prompt_template_format(config),
            )
            response = (
                execution.output[i]
                if execution.output and isinstance(execution.output, list)
                else execution.output
            )
            for prompt_eval_config_id in prompt_eval_config_ids:
                evaluation = evaluation_configs.get(id=prompt_eval_config_id)
                self.run_eval_id(
                    prompt_eval_config_id,
                    response,
                    messages_with_replacement,
                    variable_combination,
                    organization_id,
                    template,
                    evaluation,
                    None,
                    execution,
                    run_index,
                    i,
                )

        except Exception as e:
            logger.exception(f"Error for index {i}: {e}")

    # TODO: should make this celery later
    def run_evals_task(
        self, template, executions, prompt_eval_config_ids, run_index, user_id
    ):
        logger.info(
            f"Starting evaluation task for template {template.id} with executions {executions}"
        )
        try:
            user = User.objects.get(id=user_id)
        except User.DoesNotExist:
            user = None
        try:
            # prompt_configs = template.prompt_config if isinstance(template.prompt_config, list) else [template.prompt_config]
            organization_id = template.organization.id
            evaluation_configs = PromptEvalConfig.objects.filter(
                _eval_binding_scope_q(template),
                id__in=prompt_eval_config_ids,
                prompt_template=template,
                deleted=False,
            )

            def get_max_len(variable_names):
                return (
                    1
                    if run_index is not None
                    else max(
                        (
                            len(v)
                            for v in normalize_prompt_variable_names(
                                variable_names
                            ).values()
                        ),
                        default=1,
                    )
                )

            total_count = sum(
                len(prompt_eval_config_ids) * get_max_len(execution.variable_names)
                for execution in list(executions)
            )
            for prompt_eval_id in prompt_eval_config_ids:
                properties = get_mixpanel_properties(
                    user=user,
                    source=MixpanelSources.WORKBENCH.value,
                    count=total_count,
                    prompt_template=template,
                    eval_id=prompt_eval_id,
                )
                track_mixpanel_event(MixpanelEvents.EVAL_RUN_STARTED.value, properties)

            for execution in executions:  # prompt template versions
                variable_names = normalize_prompt_variable_names(
                    execution.variable_names
                )
                max_len = max(
                    (len(values) for values in variable_names.values()), default=1
                )

                # Initialize evaluation results atomically
                with transaction.atomic():
                    # Use no_workspace_objects manager to avoid the outer join issue with select_for_update
                    execution = (
                        PromptVersion.no_workspace_objects.select_for_update().get(
                            id=execution.id
                        )
                    )
                    eval_results = execution.evaluation_results or {}

                    for prompt_eval_config_id in prompt_eval_config_ids:
                        evaluation = evaluation_configs.get(id=prompt_eval_config_id)
                        if run_index is not None:
                            if str(prompt_eval_config_id) not in eval_results:
                                eval_results[str(evaluation.id)] = {
                                    "name": evaluation.name or "Unknown",
                                    "average_score": None,
                                    "results": [
                                        {"status": StatusType.COMPLETED.value}
                                        for _ in range(max_len)
                                    ],
                                }
                            results = eval_results[str(prompt_eval_config_id)][
                                "results"
                            ]
                            while len(results) <= run_index:
                                results.append({"status": StatusType.COMPLETED.value})
                            results[run_index] = {"status": StatusType.RUNNING.value}

                        else:
                            eval_results[str(evaluation.id)] = {
                                "name": evaluation.name or "Unknown",
                                "average_score": None,
                                "results": [
                                    {"status": StatusType.RUNNING.value}
                                    for _ in range(max_len)
                                ],
                            }

                    execution.evaluation_results = eval_results
                    execution.save(update_fields=["evaluation_results"])

            successful_count = 0
            failed = 0
            for execution in executions:
                variable_names = normalize_prompt_variable_names(
                    execution.variable_names
                )

                max_len = max(
                    (len(values) for values in variable_names.values()), default=1
                )
                futures = []
                for i in range(max_len):
                    # Map the current index to the variable values
                    if run_index is not None and run_index != i:
                        continue
                    futures.append(
                        submit_with_retry(
                            _PROMPT_TEMPLATE_EXECUTOR,
                            self.run_single_eval,
                            execution,
                            variable_names,
                            i,
                            evaluation_configs,
                            organization_id,
                            template,
                            prompt_eval_config_ids,
                            run_index,
                        )
                    )
                # log error if any of the futures failed
                for future in futures:
                    try:
                        future.result()
                        successful_count += 1
                    except Exception:
                        failed += 1

            for prompt_eval_id in prompt_eval_config_ids:
                properties = get_mixpanel_properties(
                    user=user,
                    source=MixpanelSources.WORKBENCH.value,
                    count=successful_count,
                    failed=failed,
                    prompt_template=template,
                    eval_id=prompt_eval_id,
                )
                track_mixpanel_event(
                    MixpanelEvents.EVAL_RUN_COMPLETED.value, properties
                )

        except Exception as e:
            logger.exception(f"Error in run method: {e}")

    @validated_request(query_serializer=PromptVersionsQuerySerializer)
    @action(detail=True, methods=["get"])
    def versions(self, request, pk=None):
        try:
            template = self.get_object()
            org = request_organization(request)
            if org is None:
                return self._gm.forbidden_response("Organization context is required.")
            versions = order_by_version_number(
                PromptVersion.objects.filter(
                    original_template=template,
                    original_template__organization=org,
                    deleted=False,
                ).select_related("original_template__workspace")
            )

            page = self.paginate_queryset(versions)
            if getattr(request, "mcp_response", False):
                compact_rows = [
                    _compact_prompt_version(version)
                    for version in (page if page is not None else versions)
                ]
                if page is not None:
                    return self.paginator.get_paginated_response(compact_rows)
                return self._gm.success_response(compact_rows)
            serializer = PromptHistoryExecutionSerializer(
                page if page is not None else versions,
                many=True,
                context={"request": request},
            )
            if page is not None:
                return self.paginator.get_paginated_response(serializer.data)

            return self._gm.success_response(serializer.data)
        except (Http404, APIException):
            raise
        except Exception as e:
            logger.exception(f"Error in versions method: {e}")
            return self._gm.internal_server_error_response(str(e))

    @validated_request(
        request_serializer=VersionDefaultSerializer,
        responses={200: PromptSetDefaultResponseSerializer},
        validation_error_response=lambda errors: GeneralMethods().bad_request(
            str(errors)
        ),
    )
    @action(detail=True, methods=["post"])
    def set_default(self, request, pk=None):
        """
        Set a specific version of a prompt template as default, named by
        version_name ("v3") or by version_id. A version of another template
        answers 400.
        """
        template = self.get_object()
        validated_data = request.validated_data

        try:
            with transaction.atomic():
                # Every default and label writer locks the template row first,
                # so concurrent changes serialise in one lock order.
                PromptTemplate.objects.filter(id=template.id).select_for_update(
                    of=("self",)
                ).first()
                version_obj = set_default_prompt_version(
                    template=template,
                    version_id=validated_data.get("version_id"),
                    version_name=validated_data.get("version_name"),
                )

            return self._gm.success_response(
                PromptHistoryExecutionSerializer(version_obj).data
            )
        except PromptVersion.DoesNotExist:
            return self._gm.bad_request("Prompt Version Not Found")

    @action(detail=False, methods=["post"], url_path="bulk-delete")
    def bulk_delete(self, request):
        """
        Bulk delete prompt templates
        """
        try:
            ids = request.data.get("ids", [])
            if not ids:
                return self._gm.bad_request("No IDs provided for deletion")

            org = request_organization(request)
            if org is None:
                return self._gm.forbidden_response("Organization context is required.")
            templates = PromptTemplate.objects.filter(
                id__in=ids,
                organization=org,
            )
            if not templates.exists():
                return self._gm.bad_request("No valid IDs provided for deletion")

            for template in templates:
                self.perform_destroy(template)

            return self._gm.success_response("Templates deleted successfully")
        except OperationalError as e:
            # Each template is deleted in its own transaction. A deadlock rolls
            # back the template it hit (and stops the loop); templates deleted
            # before it stay deleted, so a retry deletes the rest.
            if not is_deadlock(e):
                raise
            logger.warning("prompt_template_bulk_delete_deadlock")
            return self._gm.custom_error_response(
                status.HTTP_409_CONFLICT, DEADLOCK_PARTIAL_RETRY_MESSAGE
            )
        except (Http404, APIException):
            raise
        except (DjangoValidationError, ValueError):
            return self._gm.bad_request("Invalid template ID.")
        except Exception as e:
            logger.exception(f"Error in bulk_delete method: {e}")
            return self._gm.internal_server_error_response(str(e))

    @action(detail=True, methods=["post"])
    def commit(self, request, pk=None):
        try:
            serializer = CommitSerializer(data=request.data)
            if not serializer.is_valid():
                return self._gm.bad_request(parse_serialized_errors(serializer))
            validated_data = serializer.validated_data

            template = self.get_object()
            org = request_organization(request)
            if org is None:
                return self._gm.forbidden_response("Organization context is required.")
            try:
                version_obj = PromptVersion.objects.get(
                    original_template=template,
                    original_template__organization=org,
                    template_version=validated_data.get("version_name"),
                )
            except PromptVersion.DoesNotExist:
                return self._gm.bad_request("Prompt Version Not Found")

            version_obj.commit_message = validated_data.get("message")
            version_obj.is_draft = validated_data.get("is_draft", False)

            update_fields = ["commit_message", "updated_at", "is_draft"]
            if validated_data.get("set_default"):
                with transaction.atomic():
                    # Same template lock as set_default and the label writers,
                    # taken before any version row is written.
                    PromptTemplate.objects.filter(id=template.id).select_for_update(
                        of=("self",)
                    ).first()
                    PromptVersion.objects.filter(
                        original_template=template,
                        deleted=False,
                    ).exclude(pk=version_obj.pk).update(
                        is_default=False,
                        updated_at=timezone.now(),
                    )
                    version_obj.is_default = True
                    version_obj.save(update_fields=[*update_fields, "is_default"])
            else:
                version_obj.save(update_fields=update_fields)

            if request.headers.get("X-Api-Key") is not None:
                properties = get_mixpanel_properties(
                    user=request.user,
                    prompt_template=template,
                    message=validated_data.get("message"),
                )
                track_mixpanel_event(MixpanelEvents.SDK_PROMPT_COMMIT.value, properties)

            return self._gm.success_response(
                f"Commit for {template.name} {version_obj.template_version} has been added"
            )
        except (Http404, APIException):
            raise
        except Exception as e:
            logger.exception(f"Error in commit method: {e}")
            return self._gm.internal_server_error_response(
                get_error_message("UNABLE_TO_COMMIT")
            )

    def perform_destroy(self, instance):
        delete_prompt_template(instance)

    @action(detail=False, methods=["post"], url_path="generate-prompt")
    def generate_prompt(self, request):
        org = request_organization(request)
        if org is None:
            return self._gm.forbidden_response("Organization context is required.")
        return _prompt_job_unavailable()

    @action(detail=False, methods=["post"], url_path="improve-prompt")
    def improve_prompt(self, request):
        from tfc.capabilities.optimization import uses_cloud_optimization_plan
        from tfc.ee_gating import EEFeature, check_ee_feature

        org = request_organization(request)
        if org is None:
            return self._gm.forbidden_response("Organization context is required.")
        if uses_cloud_optimization_plan():
            check_ee_feature(EEFeature.OPTIMIZATION, org_id=str(org.id))
        return _prompt_job_unavailable()

    @action(detail=True, methods=["get"], url_path="get-sdk-code/(?P<language>[^/.]+)?")
    def get_sdk_code(self, request, pk=None, language=None):
        """
        Get the prompt code in the requested format. If no format is specified, returns all formats.
        Supported languages: python, typescript, curl, langchain, nodejs, go

        Args:
            language (str, optional): Specific language code to return. Defaults to None (returns all).
        """
        try:
            # Not get_object(): it applies the list filters to the query string,
            # and ``version`` selects the version to show here.
            template = get_object_or_404(self.get_queryset(), pk=pk)
            api_url = f"{sdk_api_url()}/model-hub/prompt-templates/{template.id}/run_template/"
            org = request_organization(request)
            if org is None:
                return self._gm.forbidden_response("Organization context is required.")
            versions = PromptVersion.objects.filter(
                original_template=template,
                original_template__organization=org,
            )
            requested_version = request.query_params.get("version")
            if requested_version:
                selected = versions.filter(
                    template_version__iexact=requested_version
                ).first()
            else:
                selected = versions.order_by("-is_default", "-created_at").first()
            if selected is None:
                return self._gm.bad_request(get_error_message("VERSION_NOT_EXIST"))

            # Get the template configuration
            prompt_config_snapshot = selected.prompt_config_snapshot or {}
            prompt_config = (
                prompt_config_snapshot
                if isinstance(prompt_config_snapshot, list)
                else [prompt_config_snapshot]
            )
            variable_names = normalize_prompt_variable_names(
                (selected.variable_names if requested_version else None)
                or template.variable_names
            )
            evaluation_configs = selected.evaluation_configs
            first_prompt_config = (
                prompt_config[0]
                if prompt_config and isinstance(prompt_config[0], dict)
                else {}
            )
            first_configuration = first_prompt_config.get("configuration", {})

            # The body run_template accepts: older rows can hold other shapes.
            payload = {
                "name": template.name,
                "prompt_config": prompt_config,
                "variable_names": variable_names,
                "evaluation_configs": (
                    evaluation_configs if isinstance(evaluation_configs, list) else []
                ),
                "is_run": True,
            }
            if requested_version:
                payload["version"] = selected.template_version

            code_templates = render_prompt_sdk_code(
                api_url=api_url,
                payload=payload,
                model=first_configuration.get("model") or "gpt-4o",
                temperature=first_configuration.get("temperature", 0.7),
            )

            # If a specific language is requested
            if language:
                language = language.lower()
                if language in code_templates:
                    return self._gm.success_response(
                        {language: code_templates[language]}
                    )
                else:
                    return self._gm.bad_request(
                        {
                            "error": f"Unsupported language: {language}. Available options are: {', '.join(code_templates.keys())}"
                        }
                    )

            # If no specific language is requested, return all
            return self._gm.success_response(code_templates)

        except (Http404, APIException):
            raise
        except Exception as e:
            logger.exception(f"Error in generating SDK: {str(e)}")
            traceback.print_exc()
            return self._gm.bad_request(
                {
                    "error": f"Failed to generate SDK code: {get_error_message('FAILED_TO_GENERATE_SDK_CODE')}"
                }
            )

    @action(detail=False, methods=["post"], url_path="analyze-prompt")
    def analyze_prompt(self, request):
        try:
            """
            Analyze a prompt and provide improvement suggestions.

            Args:
                request (Request): The request object containing 'prompt' and 'explanation'.

            Returns:
                Response: A response with improvement suggestions.
            """
            prompt = request.data.get("prompt")
            prompt = replace_ids_with_column_name(prompt, request)
            explanation = request.data.get("explanation")
            example = request.data.get("example", {})

            # Validate the input
            if not prompt:
                return self._gm.bad_request(get_error_message("MISSING_PROMPT"))

            if not explanation:
                return self._gm.bad_request(get_error_message("MISSING_EXPLANATION"))

            payload = {"prompt": prompt, "example": example, "feedback": explanation}

            from model_hub.utils.prompt_generate_llm import (
                PromptGenerateCredentialsError,
                _is_cloud_deployment,
                configure_prompt_generator_llm,
            )

            org_obj = request_organization(request)
            if org_obj is None:
                return self._gm.forbidden_response("Organization context is required.")
            org_id = str(org_obj.id)
            workspace = getattr(request, "workspace", None)
            ws_id = str(workspace.id) if workspace is not None else None
            prompt_agent = PromptSuggestionGenerator()
            try:
                configure_prompt_generator_llm(
                    prompt_agent,
                    organization_id=org_id,
                    workspace_id=ws_id,
                )
            except PromptGenerateCredentialsError as exc:
                return self._gm.bad_request(str(exc))

            # Admit and meter Prompt Suggestions against AI credits.
            _check_usage: Any = None
            _BillingEventType: Any = None
            _UsageEvent: Any = None
            _BillingConfig: Any = None
            _emit: Any = None
            _refund: Any = None
            _llm_usage_properties: Any = None
            try:
                from ee.usage.schemas.event_types import (
                    BillingEventType as _BillingEventType,
                )
                from ee.usage.schemas.events import UsageEvent as _UsageEvent
                from ee.usage.services.config import BillingConfig as _BillingConfig
                from ee.usage.services.emitter import emit as _emit
                from ee.usage.services.metering import check_usage as _check_usage
                from ee.usage.utils.event_properties import (
                    llm_usage_properties as _llm_usage_properties,
                )
                from ee.usage.utils.usage_entries import (
                    refund_cost_for_api_call as _refund,
                )
            except ImportError:
                pass

            is_cloud = _is_cloud_deployment()
            if is_cloud and (
                not callable(_check_usage)
                or _BillingEventType is None
                or _UsageEvent is None
                or _BillingConfig is None
                or not callable(_emit)
                or log_and_deduct_cost_for_api_request is None
            ):
                logger.error(
                    "analyze_prompt_billing_dependencies_unavailable",
                    organization_id=org_id,
                )
                return self._gm.custom_error_response(
                    status.HTTP_503_SERVICE_UNAVAILABLE,
                    {
                        "message": "Prompt suggestion billing is temporarily unavailable."
                    },
                )

            if (
                callable(_check_usage)
                and _BillingEventType is not None
                and org_obj is not None
            ):
                usage_check = _check_usage(
                    str(org_obj.id),
                    _BillingEventType.AI_PROMPT_IMPROVEMENT,
                )
                if not usage_check.allowed:
                    limited = self._gm.custom_error_response(
                        status.HTTP_402_PAYMENT_REQUIRED,
                        {
                            "message": usage_check.reason or "Usage limit exceeded",
                            "error_code": "USAGE_LIMIT_EXCEEDED",
                        },
                    )
                    limited.data["error_code"] = "USAGE_LIMIT_EXCEEDED"
                    return limited

            call_log_row = None
            if log_and_deduct_cost_for_api_request is not None and org_obj is not None:
                input_text = f"{prompt}\n{explanation}"
                call_log_row = log_and_deduct_cost_for_api_request(
                    org_obj,
                    APICallTypeChoices.PROMPT_BENCH.value,
                    config={
                        "input_tokens": (
                            count_text_tokens(input_text)
                            if callable(count_text_tokens)
                            else 0
                        )
                    },
                    source="analyze_prompt",
                    workspace=workspace,
                )
                if (
                    call_log_row is None
                    or call_log_row.status != APICallStatusChoices.PROCESSING.value
                ):
                    return self._gm.bad_request(
                        get_error_message("INSUFFICIENT_CREDITS")
                    )

            try:
                optimized_suggestion = prompt_agent._prompt_suggestion(payload=payload)
                if (
                    not isinstance(optimized_suggestion, str)
                    or not optimized_suggestion.strip()
                ):
                    raise ValueError("Prompt suggestion returned empty output")

                # Validate complete billing evidence before settling.
                agent_llm = getattr(prompt_agent, "llm", None)
                usage_event = None
                if agent_llm is not None:
                    import math

                    from agentic_eval.core_evals.fi_utils.token_count_helper import (
                        cost_is_unknown,
                    )

                    call_counts = getattr(agent_llm, "_call_counts", None)
                    raw_missing = (
                        call_counts.get("missing_usage", 0)
                        if isinstance(call_counts, dict)
                        else 0
                    )
                    missing_usage = (
                        raw_missing
                        if isinstance(raw_missing, int)
                        and not isinstance(raw_missing, bool)
                        else 0
                    )
                    llm_cost = getattr(agent_llm, "cost", None) or {}
                    actual_cost = llm_cost.get("total_cost")
                    valid_cost = (
                        actual_cost is not None
                        and isinstance(actual_cost, (int, float))
                        and not isinstance(actual_cost, bool)
                        and math.isfinite(float(actual_cost))
                        and float(actual_cost) >= 0
                    )
                    if missing_usage > 0 or cost_is_unknown(llm_cost) or not valid_cost:
                        logger.error(
                            "analyze_prompt_billing_reconciliation",
                            organization_id=str(org_id or ""),
                            missing_usage=missing_usage,
                        )
                        raise ValueError(
                            "Prompt suggestion provider did not report complete billable usage"
                        )

                    if (
                        org_obj is not None
                        and _UsageEvent is not None
                        and _BillingEventType is not None
                        and _BillingConfig is not None
                    ):
                        usage_props = (
                            _llm_usage_properties(prompt_agent)
                            if callable(_llm_usage_properties)
                            else {}
                        )
                        raw_log_id = (
                            getattr(call_log_row, "log_id", None)
                            if call_log_row is not None
                            else None
                        )
                        event_id = (
                            str(
                                uuid.uuid5(
                                    UUID("6f3f2d70-48e0-4d39-993d-8d808c3b9f5b"),
                                    f"analyze:{raw_log_id}",
                                )
                            )
                            if isinstance(raw_log_id, (str, uuid.UUID))
                            and str(raw_log_id).strip()
                            else single_run_event_id()
                        )
                        usage_event = _UsageEvent(
                            event_id=event_id,
                            org_id=str(org_obj.id),
                            event_type=_BillingEventType.AI_PROMPT_IMPROVEMENT,
                            amount=_BillingConfig.get().calculate_ai_credits(
                                actual_cost
                            ),
                            properties={
                                "source": "analyze_prompt",
                                "workspace_id": str(ws_id or ""),
                                "raw_cost_usd": str(actual_cost),
                                **usage_props,
                            },
                        )

                if is_cloud and (usage_event is None or call_log_row is None):
                    raise RuntimeError(
                        "Prompt suggestion billing event could not be recorded on Cloud"
                    )

                # Match direct_prompt_settlement's canonical PG/Redis boundary:
                # durably persist config["usage_event"] and SUCCESS inside
                # transaction.atomic() and emit only via transaction.on_commit
                # so a DB failure never emits an orphaned charge, while a lost
                # Redis ack retries idempotently via emitter's unsent queue
                # without falsely marking a charged run as ERROR.
                from functools import partial

                if call_log_row is not None:
                    with transaction.atomic():
                        existing_cfg = call_log_row.config or {}
                        if isinstance(existing_cfg, str):
                            try:
                                existing_cfg = json.loads(existing_cfg)
                            except ValueError:
                                existing_cfg = {}
                        existing_cfg["output_tokens"] = (
                            count_text_tokens(str(optimized_suggestion or ""))
                            if callable(count_text_tokens)
                            else 0
                        )
                        if usage_event is not None:
                            existing_cfg["usage_event"] = usage_event.model_dump(
                                mode="json"
                            )
                        call_log_row.config = json.dumps(existing_cfg, default=str)
                        call_log_row.status = APICallStatusChoices.SUCCESS.value
                        call_log_row.save(update_fields=["config", "status"])
                        if usage_event is not None and callable(_emit):
                            transaction.on_commit(
                                partial(_emit, usage_event), robust=True
                            )
                elif usage_event is not None and callable(_emit):
                    _emit(usage_event)
            except Exception:
                if call_log_row is not None:
                    call_log_row.status = APICallStatusChoices.ERROR.value
                    try:
                        call_log_row.save(update_fields=["status"])
                    except Exception:
                        logger.exception("analyze_prompt_error_log_save_failed")
                    if (
                        callable(_refund)
                        and getattr(call_log_row, "deducted_cost", 0) > 0
                    ):
                        _refund(call_log_row)
                raise

            # Return the analysis results
            return self._gm.success_response(
                {
                    "improvement_suggestions": optimized_suggestion,
                }
            )

        except APIException:
            raise
        except Exception as e:
            logger.exception(f"Error in analyzing the prompt: {str(e)}")
            traceback.print_exc()
        return self._gm.bad_request(
            {
                "error": f"Failed to analyze prompt: {get_error_message('FAILED_TO_ANALYSED_PROMPT')}"
            }
        )

    @action(detail=False, methods=["post"], url_path="generate-variables")
    def generate_variables(self, request):
        """
        Generate synthetic data for prompt variables using the SyntheticDataAgent.

        Expected payload:
        {
            "prompt_name": "string",
            "prompt_instructions": "list/array" ,
            "variable_names": ["string"],
            "variable_count": "int",
            "generation_type": "prompt"
        }
        """
        max_variable_count = 10
        try:
            # Validate required fields
            prompt_name = request.data.get("prompt_name")
            variable_names = request.data.get("variable_names")
            raw_variable_count = request.data.get("variable_count", 1)

            if (
                not prompt_name
                or not variable_names
                or not isinstance(variable_names, list)
            ):
                return self._gm.bad_request(
                    get_error_message("MISSING_PROMPT_NAME_AND_VARIABLE_NAME")
                )

            if (
                isinstance(raw_variable_count, bool)
                or not isinstance(raw_variable_count, int)
                or raw_variable_count < 1
                or raw_variable_count > max_variable_count
            ):
                return self._gm.bad_request(
                    f"variable_count must be an integer between 1 and {max_variable_count}."
                )
            variable_count = raw_variable_count

            organization = request_organization(request)
            if organization is None:
                return self._gm.forbidden_response("Organization context is required.")
            _check_usage: Any = None
            try:
                from ee.usage.services.metering import check_usage as _check_usage
            except ImportError:
                _check_usage = None
            if callable(_check_usage) and organization is not None:
                usage_check = _check_usage(
                    str(organization.id),
                    APICallTypeChoices.PROMPT_BENCH.value,
                    amount=variable_count,
                )
                if not usage_check.allowed:
                    limited = self._gm.custom_error_response(
                        status.HTTP_402_PAYMENT_REQUIRED,
                        {
                            "message": usage_check.reason or "Usage limit exceeded",
                            "error_code": "USAGE_LIMIT_EXCEEDED",
                        },
                    )
                    limited.data["error_code"] = "USAGE_LIMIT_EXCEEDED"
                    return limited

            prompt_instructions = request.data.get("prompt_instructions")
            token_text = f"{prompt_name} {' '.join(str(v) for v in variable_names)}"
            if prompt_instructions:
                token_text = f"{token_text} {prompt_instructions}"
            billing_config = {
                "input_tokens": (
                    count_text_tokens(token_text) if callable(count_text_tokens) else 0
                ),
                "variable_count": variable_count,
            }
            if log_and_deduct_cost_for_api_request is not None:
                call_log_row = log_and_deduct_cost_for_api_request(
                    organization,
                    APICallTypeChoices.PROMPT_BENCH.value,
                    config=billing_config,
                    source="generate_variables",
                    workspace=getattr(request, "workspace", None),
                )
                if (
                    call_log_row is None
                    or call_log_row.status != APICallStatusChoices.PROCESSING.value
                ):
                    return self._gm.bad_request(
                        get_error_message("INSUFFICIENT_CREDITS")
                    )

            # Create payload for the agent
            payload = {
                "prompt_name": prompt_name,
                "variable_names": variable_names,
                "batch_size": variable_count,
                "generation_type": "prompt",
            }

            # Add optional prompt_instructions if provided
            if prompt_instructions:
                payload["prompt_instructions"] = str(prompt_instructions)

            # Initialize agent and generate data
            agent = SyntheticDataAgent()
            result = agent.generate_and_validate(payload)

            # Convert DataFrame to dictionary of lists
            variables_dict = {}
            for column in result.columns:
                variables_dict[column] = result[column].tolist()

            return self._gm.success_response({"variables": variables_dict})

        except APIException:
            raise
        except Exception as e:
            logger.exception(f"Error in generating variable values: {str(e)}")
            traceback.print_exc()
            return self._gm.bad_request(f"Failed to generate variable values: {str(e)}")

    @action(detail=True, methods=["post"], url_path="save-name")
    def save_name(self, request, pk=None):
        """
        Save/update the name for a template.

        Args:
            request (Request): The request object containing 'name' in the body
            pk (str): The template ID

        Returns:
            Response: Success/error response with updated template data
        """
        try:
            template = self.get_object()
            name = request.data.get("name")
            if isinstance(name, str):
                name = name.strip()

            if not name:
                return self._gm.bad_request(get_error_message("MISSING_NAME"))
            if not isinstance(name, str):
                return self._gm.bad_request("Name must be text.")
            if len(name) > PROMPT_NAME_MAX_LENGTH:
                return self._gm.bad_request(
                    f"Name must have at most {PROMPT_NAME_MAX_LENGTH} characters."
                )

            org = request_organization(self.request)
            if org is None:
                return self._gm.forbidden_response("Organization context is required.")
            # Check if name already exists for another template
            with transaction.atomic():
                if name != template.name and not claim_prompt_name(
                    request, org, name, exclude_id=template.id
                ):
                    return self._duplicate_name_response()

                template.name = name
                template.save()

            return self._gm.success_response(PromptTemplateSerializer(template).data)

        except (Http404, APIException):
            raise
        except Exception as e:
            logger.exception(f"Error in saving template name: {str(e)}")
            return self._gm.bad_request(f"Failed to save template name: {str(e)}")

    @action(detail=True, methods=["post"], url_path="save-prompt-folder")
    def save_prompt_folder(self, request, pk=None):
        try:
            template = self.get_object()
            prompt_folder_id = request.data.get("prompt_folder_id")

            if not prompt_folder_id:
                return self._gm.bad_request("Prompt folder information not sent")

            org = request_organization(self.request)
            if org is None:
                return self._gm.forbidden_response("Organization context is required.")
            prompt_folder = PromptFolder.no_workspace_objects.filter(
                request_workspace_filter(request),
                id=prompt_folder_id,
                organization=org,
                deleted=False,
            ).first()
            if prompt_folder is None:
                return self._gm.bad_request("Prompt folder not found")

            template.prompt_folder = prompt_folder
            template.save()

            return self._gm.success_response(PromptTemplateSerializer(template).data)

        except (Http404, APIException):
            raise
        except Exception as e:
            logger.exception(f"Error in saving prompt folder: {str(e)}")
            return self._gm.bad_request(f"Failed to save prompt folder: {str(e)}")


class ColumnValuesAPIView(APIView):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    @validated_request(
        request_serializer=ColumnValuesRequestSerializer,
        responses={200: ColumnValuesResponseSerializer, **MODEL_HUB_ERROR_RESPONSES},
        reject_unknown_fields=True,
    )
    def post(self, request, *args, **kwargs):
        try:
            data = request.validated_data
            dataset_id = data.get("dataset_id")
            column_placeholders = data.get("column_placeholders")

            # Ensure dataset_id and column_placeholders are provided
            if not dataset_id or not column_placeholders:
                return self._gm.bad_request(
                    get_error_message("MISSING_REQUIRED_FIELDS")
                )

            dataset = scoped_dataset_queryset(request).filter(id=dataset_id).first()
            if dataset is None:
                return self._gm.not_found("Dataset not found")

            # Initialize the response dictionary to hold column values
            column_values = {}

            # Iterate over the column placeholders and fetch corresponding column values
            for placeholder_key, column_id in column_placeholders.items():
                column = (
                    scoped_column_queryset(request)
                    .filter(id=column_id, dataset=dataset)
                    .first()
                )
                if column is None:
                    return self._gm.bad_request(
                        {
                            "error": f"{get_error_message('COLUMN_NOT_FOUND')} {column_id}"
                        }
                    )

                # Fetch the rows for the dataset
                rows = Row.objects.filter(dataset=dataset, deleted=False).order_by(
                    "order"
                )[:10]

                # Get column values for the rows
                values = self._get_column_values_for_rows(dataset, column, rows)

                # Add column_id and column_name to the response
                column_values[placeholder_key] = {
                    "column_id": column.id,  # Add column id
                    "column_name": column.name,  # Add column name
                    "values": values,  # Add the column values
                }

            return self._gm.success_response({"result": column_values})

        except Exception as e:
            logger.exception(f"Error in fetching column values: {str(e)}")
            return self._gm.bad_request(
                get_error_message("FAILED_TO_GET_COLUMN_VALUES")
            )

    def _get_column_values_for_rows(self, dataset, column, rows):
        """
        Helper method to fetch the values of a given column for all rows in the dataset.
        If no value is found, it appends "unavailable".
        """
        column_values = []

        for row in rows:
            try:
                cell = Cell.objects.get(dataset=dataset, column=column, row=row)
                if cell.value:
                    column_values.append(cell.value)
                else:
                    column_values.append("")
            except Cell.DoesNotExist:
                column_values.append("")

        return column_values


class PromptExecutionViewSet(BaseModelViewSetMixin, viewsets.ReadOnlyModelViewSet):
    queryset = PromptTemplate.no_workspace_objects.all()
    serializer_class = PromptExecutionSerializer
    permission_classes = [IsAuthenticated]
    pagination_class = ExtendedPageNumberPagination
    filter_backends = [
        DjangoFilterBackend,
        filters.SearchFilter,
        filters.OrderingFilter,
    ]
    filterset_class = PromptExecutionFilter
    search_fields = ["name"]
    ordering_fields = ["created_at", "name", "updated_at"]
    _gm = GeneralMethods()

    def get_queryset(self):
        latest_versions = order_by_version_number(
            PromptVersion.objects.filter(deleted=False), "-is_default"
        )

        # Get base queryset with automatic filtering from mixin
        queryset = super().get_queryset()

        send_all = self.request.query_params.get("send_all", "").lower() == "true"
        # A request the mixin answered with no rows keeps none here too.
        if send_all and not reads_no_workspace_rows(self.request):
            org = request_organization(self.request)
            if org is None:
                return PromptTemplate.objects.none()
            queryset = PromptTemplate.objects.filter(
                organization=org,
                deleted=False,
            ).select_related("prompt_folder", "created_by")

        # Apply prompt_folder filtering if provided via query parameter
        prompt_folder_id = self.request.query_params.get("prompt_folder")
        if prompt_folder_id:
            queryset = queryset.filter(prompt_folder_id=prompt_folder_id)

        # Apply additional ViewSet-specific optimizations
        queryset = queryset.select_related(
            "organization", "prompt_folder", "created_by"
        ).prefetch_related(
            Prefetch(
                "collaborators", queryset=User.objects.only("id", "email", "name")
            ),
            Prefetch(
                "all_executions",
                queryset=latest_versions,
                to_attr="prefetched_versions",
            ),
        )

        # Filter templates by modality (configuration.model_detail.type in prompt_config_snapshot)
        modality = self.request.query_params.getlist("modality")
        if modality and ModalityType.ALL not in modality:
            version_filter = Q(
                prompt_config_snapshot__configuration__model_detail__type__in=modality,
            )
            # Records without a type field default to 'chat'
            if ModalityType.CHAT in modality:
                version_filter |= Q(
                    prompt_config_snapshot__configuration__model_detail__type__isnull=True,
                )
            template_ids = (
                PromptVersion.objects.filter(deleted=False)
                .filter(version_filter)
                .values_list("original_template_id", flat=True)
            )
            queryset = queryset.filter(id__in=template_ids)

        return queryset

    def list(self, request, *args, **kwargs):
        try:
            # Dynamically override pagination page size if provided
            page_size = request.query_params.get("page_size")
            send_all = request.query_params.get("send_all", "").lower() == "true"

            if page_size:
                try:
                    # Clamped to the paginator's cap, like ``limit``.
                    self.paginator.page_size = min(
                        int(page_size),
                        getattr(self.paginator, "max_page_size", None)
                        or API_MAX_PAGE_SIZE,
                    )
                except (ValueError, TypeError):
                    logger.warning(f"Invalid page_size parameter: {page_size}")
                    pass

            if send_all:
                # Get combined results of prompt templates and folders
                combined_data, prompt_count = self._get_combined_templates_and_folders()

                # Handle pagination for combined data
                paginator = self.pagination_class()
                if page_size:
                    try:
                        paginator.page_size = min(
                            int(page_size),
                            getattr(paginator, "max_page_size", None)
                            or API_MAX_PAGE_SIZE,
                        )
                    except (ValueError, TypeError):
                        pass

                page = paginator.paginate_queryset(combined_data, request)
                if page is not None:
                    # Override the count in paginated response to show only prompt count
                    response = paginator.get_paginated_response(page)
                    if (
                        hasattr(response, "data")
                        and isinstance(response.data, dict)
                        and "count" in response.data
                    ):
                        response.data["count"] = prompt_count
                    return response

                return self._gm.success_response(combined_data)
            else:
                # Original behavior for prompt templates only
                queryset = self.filter_queryset(self.get_queryset())

                # Pin specific IDs to top of results
                pinned_ids_param = request.query_params.get("pinned_ids", "")
                pinned_ids = (
                    [i.strip() for i in pinned_ids_param.split(",") if i.strip()]
                    if pinned_ids_param
                    else []
                )
                if pinned_ids:
                    queryset = queryset.annotate(
                        is_pinned=Case(
                            When(id__in=pinned_ids, then=Value(0)),
                            default=Value(1),
                            output_field=IntegerField(),
                        )
                    ).order_by("is_pinned", "-updated_at")

                page = self.paginate_queryset(queryset)

                serializer = self.get_serializer(
                    page if page is not None else queryset, many=True
                )

                # Add prompt folder name to each template
                serialized_data = serializer.data

                if page is not None:
                    return self.get_paginated_response(serialized_data)

                return self._gm.success_response(serialized_data)

        except (Http404, APIException):
            raise
        except Exception as e:
            logger.exception(f"Error in list view: {str(e)}")
            return self._gm.bad_request(f"Failed to retrieve templates: {str(e)}")

    def _get_combined_templates_and_folders(self):
        """
        Get combined list of prompt templates and folders, sorted by updated_at.
        Adds a 'type' field to distinguish between PROMPT and FOLDER objects.
        Returns tuple: (combined_data, prompt_count)
        """
        # Get prompt templates
        templates_queryset = self.filter_queryset(self.get_queryset())
        templates_serializer = self.get_serializer(templates_queryset, many=True)
        templates_data = templates_serializer.data

        # Count of prompt templates (for response count)
        prompt_count = len(templates_data)

        org = request_organization(self.request)
        if org is None:
            return self._gm.forbidden_response("Organization context is required.")

        # Get root folders (no parent) and sample folders
        folders_queryset = PromptFolder.no_workspace_objects.filter(
            (
                models.Q(
                    organization=org,
                )
                & request_workspace_filter(self.request)
            )
            | models.Q(
                is_sample=True,
                organization__isnull=True,
                workspace__isnull=True,
            ),
            parent_folder=None,
            deleted=False,
        )

        name_fiilter = self.request.query_params.get("name")
        if name_fiilter:
            folders_queryset = folders_queryset.filter(name__icontains=name_fiilter)

        folders_serializer = PromptFolderSerializer(folders_queryset, many=True)
        folders_data = folders_serializer.data
        # Add type field to folders
        for folder in folders_data:
            folder["type"] = "FOLDER"

        # Add type field to templates
        for template in templates_data:
            template["type"] = "PROMPT"

        # Combine and sort by updated_at (most recent first)
        combined_data = templates_data + folders_data

        sort_by = self.request.query_params.get("sort_by", "updated_at")
        sort_direction = self.request.query_params.get("sort_order", "desc")

        # Define case-insensitive sorting key function
        def get_sort_key(item):
            value = item[sort_by]
            # For string fields, use lowercase for case-insensitive sorting
            if isinstance(value, str):
                return value.lower()
            return value

        if sort_direction.lower() == "desc":
            combined_data.sort(key=get_sort_key, reverse=True)
        else:
            combined_data.sort(key=get_sort_key, reverse=False)

        # Pin specific IDs to top of results
        pinned_ids_param = self.request.query_params.get("pinned_ids", "")
        pinned_ids = (
            [i.strip() for i in pinned_ids_param.split(",") if i.strip()]
            if pinned_ids_param
            else []
        )
        if pinned_ids:
            pinned_set = set(pinned_ids)
            pinned = [
                item for item in combined_data if str(item.get("id")) in pinned_set
            ]
            rest = [
                item for item in combined_data if str(item.get("id")) not in pinned_set
            ]
            combined_data = pinned + rest

        return combined_data, prompt_count


class PromptHistoryExecutionViewSet(
    BaseModelViewSetMixin, viewsets.ReadOnlyModelViewSet
):
    queryset = PromptVersion.no_workspace_objects.none()
    serializer_class = PromptHistoryExecutionSerializer
    permission_classes = [IsAuthenticated]
    pagination_class = HeavyListPagination
    filter_backends = [
        DjangoFilterBackend,
        filters.SearchFilter,
        filters.OrderingFilter,
    ]
    filterset_class = PromptHistoryExecutionFilter
    search_fields = ["template_version"]
    ordering_fields = ["created_at"]
    _gm = GeneralMethods()

    def get_queryset(self):
        organization = getattr(self.request, "organization", None)
        if organization is None:
            return PromptVersion.no_workspace_objects.none()
        queryset = (
            PromptVersion.no_workspace_objects.select_related(
                "original_template",
                "original_template__organization",
                "original_template__workspace",
            )
            .filter(
                request_workspace_filter(
                    self.request, field_name="original_template__workspace"
                ),
                original_template__organization=organization,
                original_template__deleted=False,
                deleted=False,
            )
            .order_by("-is_default", "-created_at")
        )

        # Get template_id from query params
        template_id = self.request.query_params.get("template_id")
        is_commit = self.request.query_params.get("is_commit", "").lower() == "true"

        if template_id:
            queryset = queryset.filter(
                original_template_id=template_id, original_template__deleted=False
            )

        if is_commit:
            queryset = queryset.filter(commit_message__isnull=False).exclude(
                commit_message=""
            )

        # Filter versions by modality (configuration.model_detail.type)
        modality = self.request.query_params.getlist("modality")
        if modality and ModalityType.ALL not in modality:
            version_filter = Q(
                prompt_config_snapshot__configuration__model_detail__type__in=modality,
            )
            # Records without a type field default to 'chat'
            if ModalityType.CHAT in modality:
                version_filter |= Q(
                    prompt_config_snapshot__configuration__model_detail__type__isnull=True,
                )
            queryset = queryset.filter(version_filter)

        return queryset

    @action(
        detail=False,
        methods=["get"],
        url_path="execution-details/(?P<execution_id>[^/.]+)",
    )
    def get_execution_details(self, request, execution_id=None):
        """
        Get detailed information about a specific PromptVersion
        """
        try:
            execution = get_object_or_404(self.get_queryset(), id=execution_id)

            serializer = PromptHistoryExecutionSerializer(execution)
            return self._gm.success_response(serializer.data)

        except Http404:
            return self._gm.not_found("Prompt execution not found")
        except Exception as e:
            logger.exception(f"Error in fetching prompt execution details: {str(e)}")
            return self._gm.bad_request(
                {
                    "error": f"Failed to fetch execution details: {get_error_message('FAILED_TO_FETCH_EXECUTION_DATA')}"
                }
            )

    @staticmethod
    def _preferred_version_id(versions):
        """Choose a saved default, otherwise the latest non-draft, from versions."""
        return Subquery(
            versions.filter(Q(is_default=True) | Q(is_draft=False))
            .order_by("-is_default", "-created_at", "-pk")
            .values("pk")[:1]
        )

    def list(self, request, *args, **kwargs):
        try:
            queryset = self.filter_queryset(self.get_queryset())
            template_id = request.query_params.get("template_id")

            organization = getattr(request, "organization", None)
            if (
                template_id
                and not limit_to_readable_workspace(
                    PromptTemplate.objects.filter(
                        id=template_id,
                        organization=organization,
                        deleted=False,
                    ),
                    request,
                    organization=organization,
                ).exists()
            ):
                return self._gm.bad_request(get_error_message("TEMPLATE_NOT_EXISTS"))

            requested = request.query_params.get("ordering", "").split(",")
            explicit_order = any(
                term.strip().lstrip("-") in self.ordering_fields for term in requested
            )
            if template_id and not explicit_order:
                # Pin the preferred visible row without reordering the rest by draft.
                first_id = self._preferred_version_id(queryset)
                queryset = queryset.order_by(
                    Case(When(pk=first_id, then=0), default=1), "-created_at", "-pk"
                )

            # The badge uses the full template history, not the filtered versions.
            history = PromptVersion.no_workspace_objects.filter(
                original_template_id=OuterRef("original_template_id"), deleted=False
            )
            queryset = queryset.annotate(
                effective_default_id=self._preferred_version_id(history)
            )
            page = self.paginate_queryset(queryset)
            result_set = page if page is not None else queryset
            serializer = self.get_serializer(result_set, many=True)
            data = list(serializer.data)

            for row, item in zip(result_set, data, strict=True):
                item["is_default"] = row.pk == row.effective_default_id
                template = row.original_template
                item["created_by"] = (
                    template.created_by.name
                    if template.created_by
                    else template.organization.name
                )

            if page is not None:
                return self.get_paginated_response(data)

            return self._gm.success_response(data)
        except Exception as e:
            logger.exception(f"Error in list view: {str(e)}")
            return self._gm.bad_request(
                get_error_message("UNABLE_TO_FETCH_TEMPLATE_HISTORY")
            )


@temporal_activity(time_limit=3600, queue="default")
def run_template_task(
    template_id,
    evaluation_configs,
    organization_id,
    is_run,
    version_to_run,
    run_index=None,
):
    """
    Celery task to run the template asynchronously
    """
    try:
        template = PromptTemplate.objects.get(id=template_id)
        view = PromptTemplateViewSet()
        template.status = StatusType.RUNNING.value
        template.save()
        result = view.run(
            template,
            organization_id,
            version_to_run,
            is_run,
            is_sdk=False,
            run_index=run_index,
        )

        # Update template version

        template.status = StatusType.COMPLETED.value
        template.save()

        return result
    except Exception as e:
        logger.exception(f"error {e}")
        template.status = StatusType.FAILED.value

        template.error_message = str(e)
        template.save()
        raise e
